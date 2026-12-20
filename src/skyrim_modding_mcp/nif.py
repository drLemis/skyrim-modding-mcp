"""Focused pure-Python reader for Skyrim SE NIF files (format 20.2.0.7).

The reader always parses the header, block type table, block sizes, string
table, and footer. It decodes a selected set of material and animation blocks
by exact block size, so unknown geometry and collision blocks are skipped
without loss. Each decoded block records whether the parser consumed the
whole block.
"""

from __future__ import annotations

import math
import struct
import sys
from array import array
from collections import Counter
from typing import Any

NIF_VERSION_SSE = 0x14020007  # 20.2.0.7


class NifError(ValueError):
    """Raised when bytes do not form a supported NIF file."""


# ---------------------------------------------------------------------------
# Enums and flags (names follow nif.xml)
# ---------------------------------------------------------------------------

TRANSFORM_MEMBER = {
    0: "TT_TRANSLATE_U",
    1: "TT_TRANSLATE_V",
    2: "TT_ROTATE",
    3: "TT_SCALE_U",
    4: "TT_SCALE_V",
}

TEX_TYPE = {
    0: "BASE_MAP",
    1: "DARK_MAP",
    2: "DETAIL_MAP",
    3: "GLOSS_MAP",
    4: "GLOW_MAP",
    5: "BUMP_MAP",
    6: "NORMAL_MAP",
    7: "PARALLAX_MAP",
    8: "DECAL_0_MAP",
    9: "DECAL_1_MAP",
    10: "DECAL_2_MAP",
    11: "DECAL_3_MAP",
}

KEY_TYPE = {
    1: "LINEAR_KEY",
    2: "QUADRATIC_KEY",
    3: "TBC_KEY",
    4: "XYZ_ROTATION_KEY",
    5: "CONST_KEY",
}

EFFECT_SHADER_CONTROLLED_VARIABLE = {
    0: "EmissiveMultiple",
    1: "Falloff Start Angle",
    2: "Falloff Stop Angle",
    3: "Falloff Start Opacity",
    4: "Falloff Stop Opacity",
    5: "Alpha Transparency",
    6: "U Offset",
    7: "U Scale",
    8: "V Offset",
    9: "V Scale",
    11: "Unknown 11",
    12: "Unknown 12",
    13: "Unknown 13",
    14: "Unknown 14",
}

LIGHTING_SHADER_CONTROLLED_FLOAT = {
    0: "Refraction Strength",
    3: "Unknown 3",
    4: "Unknown 4",
    8: "Environment Map Scale",
    9: "Glossiness",
    10: "Specular Strength",
    11: "Emissive Multiple",
    12: "Alpha",
    13: "Unknown 13",
    14: "Unknown 14",
    20: "U Offset",
    21: "U Scale",
    22: "V Offset",
    23: "V Scale",
}

LIGHTING_SHADER_CONTROLLED_USHORT = {0: "Unknown 1", 1: "Unknown 2"}
EFFECT_SHADER_CONTROLLED_COLOR = {0: "Emissive Color"}
LIGHTING_SHADER_CONTROLLED_COLOR = {0: "Specular Color", 1: "Emissive Color"}

BS_LIGHTING_SHADER_TYPE = {
    0: "Default",
    1: "Environment Map",
    2: "Glow Shader",
    3: "Parallax",
    4: "Face Tint",
    5: "Skin Tint",
    6: "Hair Tint",
    7: "Parallax Occ",
    8: "Multitexture Landscape",
    9: "LOD Landscape",
    10: "Snow",
    11: "MultiLayer Parallax",
    12: "Tree Anim",
    13: "LOD Objects",
    14: "Sparkle Snow",
    15: "LOD Objects HD",
    16: "Eye Envmap",
    17: "Cloud",
    18: "LOD Landscape Noise",
    19: "Multitexture Landscape LOD Blend",
    20: "FO4 Dismemberment",
}

TEX_CLAMP_MODE = {
    0: "CLAMP_S_CLAMP_T",
    1: "CLAMP_S_WRAP_T",
    2: "WRAP_S_CLAMP_T",
    3: "WRAP_S_WRAP_T",
}

SKYRIM_HAVOK_MATERIAL = {
    0: "SKY_HAV_MAT_NONE",
    131151687: "SKY_HAV_MAT_BROKEN_STONE",
    322207473: "SKY_HAV_MAT_MATERIAL_CARRIAGE_WHEEL",
    346811165: "SKY_HAV_MAT_MATERIAL_METAL_LIGHT",
    365420259: "SKY_HAV_MAT_LIGHT_WOOD",
    398949039: "SKY_HAV_MAT_SNOW",
    428587608: "SKY_HAV_MAT_GRAVEL",
    438912228: "SKY_HAV_MAT_MATERIAL_CHAIN_METAL",
    493553910: "SKY_HAV_MAT_BOTTLE",
    500811281: "SKY_HAV_MAT_WOOD",
    591247106: "SKY_HAV_MAT_SKIN",
    617099282: "SKY_HAV_MAT_UNKNOWN_617099282",
    732141076: "SKY_HAV_MAT_BARREL",
    781661019: "SKY_HAV_MAT_MATERIAL_CERAMIC_MEDIUM",
    790784366: "SKY_HAV_MAT_MATERIAL_BASKET",
    873356572: "SKY_HAV_MAT_ICE",
    880200008: "SKY_HAV_MAT_STAIRS_GLASS",
    899511101: "SKY_HAV_MAT_STAIRS_STONE",
    1024582599: "SKY_HAV_MAT_WATER",
    1028101969: "SKY_HAV_MAT_UNKNOWN_1028101969",
    1060167844: "SKY_HAV_MAT_MATERIAL_BLADE_1HAND",
    1264672850: "SKY_HAV_MAT_MATERIAL_BOOK",
    1286705471: "SKY_HAV_MAT_MATERIAL_CARPET",
    1288358971: "SKY_HAV_MAT_SOLID_METAL",
    1305674443: "SKY_HAV_MAT_MATERIAL_AXE_1HAND",
    1440721808: "SKY_HAV_MAT_UNKNOWN_1440721808",
    1461712277: "SKY_HAV_MAT_STAIRS_WOOD",
    1486385281: "SKY_HAV_MAT_MUD",
    1550912982: "SKY_HAV_MAT_MATERIAL_BOULDER_SMALL",
    1560365355: "SKY_HAV_MAT_STAIRS_SNOW",
    1570821952: "SKY_HAV_MAT_HEAVY_STONE",
    1574477864: "SKY_HAV_MAT_UNKNOWN_1574477864",
    1591009235: "SKY_HAV_MAT_UNKNOWN_1591009235",
    1607128641: "SKY_HAV_MAT_MATERIAL_BOWS_STAVES",
    1803571212: "SKY_HAV_MAT_MATERIAL_WOOD_AS_STAIRS",
    1848600814: "SKY_HAV_MAT_GRASS",
    1885326971: "SKY_HAV_MAT_MATERIAL_BOULDER_LARGE",
    1886078335: "SKY_HAV_MAT_MATERIAL_STONE_AS_STAIRS",
    2022742644: "SKY_HAV_MAT_MATERIAL_BLADE_2HAND",
    2025794648: "SKY_HAV_MAT_MATERIAL_BOTTLE_SMALL",
    2168343821: "SKY_HAV_MAT_SAND",
    2229413539: "SKY_HAV_MAT_HEAVY_METAL",
    2290050264: "SKY_HAV_MAT_UNKNOWN_2290050264",
    2518321175: "SKY_HAV_MAT_DRAGON",
    2617944780: "SKY_HAV_MAT_MATERIAL_BLADE_1HAND_SMALL",
    2632367422: "SKY_HAV_MAT_MATERIAL_SKIN_SMALL",
    2742858142: "SKY_HAV_MAT_MATERIAL_POTS_PANS",
    2892392795: "SKY_HAV_MAT_STAIRS_BROKEN_STONE",
    2965929619: "SKY_HAV_MAT_MATERIAL_SKIN_LARGE",
    2974920155: "SKY_HAV_MAT_ORGANIC",
    3049421844: "SKY_HAV_MAT_MATERIAL_BONE",
    3070783559: "SKY_HAV_MAT_HEAVY_WOOD",
    3074114406: "SKY_HAV_MAT_MATERIAL_CHAIN",
    3106094762: "SKY_HAV_MAT_DIRT",
    3387452107: "SKY_HAV_MAT_MATERIAL_SKIN_METAL_LARGE",
    3424720541: "SKY_HAV_MAT_MATERIAL_ARMOR_LIGHT",
    3448167928: "SKY_HAV_MAT_MATERIAL_SHIELD_LIGHT",
    3589100606: "SKY_HAV_MAT_MATERIAL_COIN",
    3702389584: "SKY_HAV_MAT_MATERIAL_SHIELD_HEAVY",
    3708432437: "SKY_HAV_MAT_MATERIAL_ARMOR_HEAVY",
    3725505938: "SKY_HAV_MAT_MATERIAL_ARROW",
    3739830338: "SKY_HAV_MAT_GLASS",
    3741512247: "SKY_HAV_MAT_STONE",
    3764646153: "SKY_HAV_MAT_MATERIAL_WATER_PUDDLE",
    3839073443: "SKY_HAV_MAT_CLOTH",
    3855001958: "SKY_HAV_MAT_MATERIAL_SKIN_METAL_SMALL",
    3895166727: "SKY_HAV_MAT_WARD",
    3934839107: "SKY_HAV_MAT_WEB",
    3969592277: "SKY_HAV_MAT_MATERIAL_BLUNT_2HAND",
    4239621792: "SKY_HAV_MAT_UNKNOWN_4239621792",
    4283869410: "SKY_HAV_MAT_MATERIAL_BOULDER_MEDIUM",
    2794252627: "SKY_HAV_MAT_UNKNOWN_2794252627",
    1668849266: "SKY_HAV_MAT_UNKNOWN_1668849266",
    1734341287: "SKY_HAV_MAT_UNKNOWN_1734341287",
    3974071006: "SKY_HAV_MAT_UNKNOWN_3974071006",
    3941234649: "SKY_HAV_MAT_UNKNOWN_3941234649",
    1820198263: "SKY_HAV_MAT_UNKNOWN_1820198263",
}

SKYRIM_LAYER = {
    0: "SKYL_UNIDENTIFIED",
    1: "SKYL_STATIC",
    2: "SKYL_ANIMSTATIC",
    3: "SKYL_TRANSPARENT",
    4: "SKYL_CLUTTER",
    5: "SKYL_WEAPON",
    6: "SKYL_PROJECTILE",
    7: "SKYL_SPELL",
    8: "SKYL_BIPED",
    9: "SKYL_TREES",
    10: "SKYL_PROPS",
    11: "SKYL_WATER",
    12: "SKYL_TRIGGER",
    13: "SKYL_TERRAIN",
    14: "SKYL_TRAP",
    15: "SKYL_NONCOLLIDABLE",
    16: "SKYL_CLOUD_TRAP",
    17: "SKYL_GROUND",
    18: "SKYL_PORTAL",
    19: "SKYL_DEBRIS_SMALL",
    20: "SKYL_DEBRIS_LARGE",
    21: "SKYL_ACOUSTIC_SPACE",
    22: "SKYL_ACTORZONE",
    23: "SKYL_PROJECTILEZONE",
    24: "SKYL_GASTRAP",
    25: "SKYL_SHELLCASING",
    26: "SKYL_TRANSPARENT_SMALL",
    27: "SKYL_INVISIBLE_WALL",
    28: "SKYL_TRANSPARENT_SMALL_ANIM",
    29: "SKYL_WARD",
    30: "SKYL_CHARCONTROLLER",
    31: "SKYL_STAIRHELPER",
    32: "SKYL_DEADBIP",
    33: "SKYL_BIPED_NO_CC",
    34: "SKYL_AVOIDBOX",
    35: "SKYL_COLLISIONBOX",
    36: "SKYL_CAMERASHPERE",
    37: "SKYL_DOORDETECTION",
    38: "SKYL_CONEPROJECTILE",
    39: "SKYL_CAMERAPICK",
    40: "SKYL_ITEMPICK",
    41: "SKYL_LINEOFSIGHT",
    42: "SKYL_PATHPICK",
    43: "SKYL_CUSTOMPICK1",
    44: "SKYL_CUSTOMPICK2",
    45: "SKYL_SPELLEXPLOSION",
    46: "SKYL_DROPPINGPICK",
    47: "SKYL_DEADACTORZONE",
    48: "SKYL_TRIGGER_FALLINGTRAP",
    49: "SKYL_NAVCUT",
    50: "SKYL_CRITTER",
    51: "SKYL_SPELLTRIGGER",
    52: "SKYL_LIVING_AND_DEAD_ACTORS",
    53: "SKYL_DETECTION",
    54: "SKYL_TRAP_TRIGGER",
}

HK_MOTION_TYPE = {
    0: "MO_SYS_INVALID",
    1: "MO_SYS_DYNAMIC",
    2: "MO_SYS_SPHERE_INERTIA",
    3: "MO_SYS_SPHERE_STABILIZED",
    4: "MO_SYS_BOX_INERTIA",
    5: "MO_SYS_BOX_STABILIZED",
    6: "MO_SYS_KEYFRAMED",
    7: "MO_SYS_FIXED",
    8: "MO_SYS_THIN_BOX",
    9: "MO_SYS_CHARACTER",
}
HK_DEACTIVATOR_TYPE = {
    0: "DEACTIVATOR_INVALID",
    1: "DEACTIVATOR_NEVER",
    2: "DEACTIVATOR_SPATIAL",
}
HK_SOLVER_DEACTIVATION = {
    0: "SOLVER_DEACTIVATION_INVALID",
    1: "SOLVER_DEACTIVATION_OFF",
    2: "SOLVER_DEACTIVATION_LOW",
    3: "SOLVER_DEACTIVATION_MEDIUM",
    4: "SOLVER_DEACTIVATION_HIGH",
    5: "SOLVER_DEACTIVATION_MAX",
}
HK_QUALITY_TYPE = {
    0: "MO_QUAL_INVALID",
    1: "MO_QUAL_FIXED",
    2: "MO_QUAL_KEYFRAMED",
    3: "MO_QUAL_DEBRIS",
    4: "MO_QUAL_MOVING",
    5: "MO_QUAL_CRITICAL",
    6: "MO_QUAL_BULLET",
    7: "MO_QUAL_USER",
    8: "MO_QUAL_CHARACTER",
    9: "MO_QUAL_KEYFRAMED_REPORT",
}
HK_RESPONSE_TYPE = {
    0: "RESPONSE_INVALID",
    1: "RESPONSE_SIMPLE_CONTACT",
    2: "RESPONSE_REPORTING",
    3: "RESPONSE_NONE",
}
BROAD_PHASE_TYPE = {
    0: "BROAD_PHASE_INVALID",
    1: "BROAD_PHASE_ENTITY",
    2: "BROAD_PHASE_PHANTOM",
    3: "BROAD_PHASE_BORDER",
}
HK_MOPP_CODE_BUILD_TYPE = {
    0: "BUILT_WITH_CHUNK_SUBDIVISION",
    1: "BUILT_WITHOUT_CHUNK_SUBDIVISION",
    2: "BUILD_NOT_SET",
}
HK_WELDING_TYPE = {
    0: "ANTICLOCKWISE",
    4: "CLOCKWISE",
    5: "TWO_SIDED",
    6: "NONE",
}
BHK_CMS_MAT_TYPE = {
    1: "SINGLE_VALUE_PER_CHUNK",
    2: "ONE_BYTE_PER_TRIANGLE",
    3: "TWO_BYTES_PER_TRIANGLE",
    4: "FOUR_BYTES_PER_TRIANGLE",
}

COLLISION_OBJECT_TYPES = frozenset(
    {
        "bhkCollisionObject",
        "bhkBlendCollisionObject",
        "bhkPCollisionObject",
        "bhkSPCollisionObject",
    }
)

COLLISION_BODY_TYPES = frozenset(
    {
        "bhkRigidBody",
        "bhkRigidBodyT",
        "bhkSimpleShapePhantom",
        "bhkAabbPhantom",
    }
)

COLLISION_SHAPE_TYPES = frozenset(
    {
        "bhkBoxShape",
        "bhkSphereShape",
        "bhkCapsuleShape",
        "bhkCylinderShape",
        "bhkConvexVerticesShape",
        "bhkCompressedMeshShape",
        "bhkMoppBvTreeShape",
        "bhkListShape",
        "bhkConvexListShape",
        "bhkTransformShape",
        "bhkConvexTransformShape",
        "bhkMultiSphereShape",
        "bhkPlaneShape",
        "bhkPackedNiTriStripsShape",
        "bhkNiTriStripsShape",
    }
)

COLLISION_DATA_TYPES = frozenset(
    {
        "bhkCompressedMeshShapeData",
        "hkPackedNiTriStripsData",
    }
)

SUPPORTED_COLLISION_TYPES = (
    COLLISION_OBJECT_TYPES
    | COLLISION_BODY_TYPES
    | COLLISION_SHAPE_TYPES
    | COLLISION_DATA_TYPES
)

SKY_OBJECT_TYPE = {
    0: "BSSM_SKY_TEXTURE",
    1: "BSSM_SKY_SUNGLARE",
    2: "BSSM_SKY",
    3: "BSSM_SKY_CLOUDS",
    5: "BSSM_SKY_STARS",
    7: "BSSM_SKY_MOON_STARS_MASK",
}

SKYRIM_SHADER_FLAGS1 = (
    "Specular",
    "Skinned",
    "Temp_Refraction",
    "Vertex_Alpha",
    "Greyscale_To_PaletteColor",
    "Greyscale_To_PaletteAlpha",
    "Use_Falloff",
    "Environment_Mapping",
    "Recieve_Shadows",
    "Cast_Shadows",
    "Facegen_Detail_Map",
    "Parallax",
    "Model_Space_Normals",
    "Non_Projective_Shadows",
    "Landscape",
    "Refraction",
    "Fire_Refraction",
    "Eye_Environment_Mapping",
    "Hair_Soft_Lighting",
    "Screendoor_Alpha_Fade",
    "Localmap_Hide_Secret",
    "FaceGen_RGB_Tint",
    "Own_Emit",
    "Projected_UV",
    "Multiple_Textures",
    "Remappable_Textures",
    "Decal",
    "Dynamic_Decal",
    "Parallax_Occlusion",
    "External_Emittance",
    "Soft_Effect",
    "ZBuffer_Test",
)

SKYRIM_SHADER_FLAGS2 = (
    "ZBuffer_Write",
    "LOD_Landscape",
    "LOD_Objects",
    "No_Fade",
    "Double_Sided",
    "Vertex_Colors",
    "Glow_Map",
    "Assume_Shadowmask",
    "Packed_Tangent",
    "Multi_Index_Snow",
    "Vertex_Lighting",
    "Uniform_Scale",
    "Fit_Slope",
    "Billboard",
    "No_LOD_Land_Blend",
    "EnvMap_Light_Fade",
    "Wireframe",
    "Weapon_Blood",
    "Hide_On_Local_Map",
    "Premult_Alpha",
    "Cloud_LOD",
    "Anisotropic_Lighting",
    "No_Transparency_Multisampling",
    "Unused01",
    "Multi_Layer_Parallax",
    "Soft_Lighting",
    "Rim_Lighting",
    "Back_Lighting",
    "Unused02",
    "Tree_Anim",
    "Effect_Lighting",
    "HD_LOD_Objects",
)

WATER_SHADER_FLAGS = (
    "DISPLACEMENT",
    "LOD",
    "DEPTH",
    "ACTOR_IN_WATER",
    "ACTOR_IN_WATER_IS_MOVING",
    "UNDERWATER",
    "REFLECTIONS",
    "REFRACTIONS",
    "VERTEX_UV",
    "VERTEX_ALPHA_DEPTH",
    "PROCEDURAL",
    "FOG",
    "UPDATE_CONSTANTS",
    "CUBEMAP",
)

# Concrete block types whose serialized data starts with NiObjectNET fields
# (name string index first, except BSLightingShaderProperty which has a uint32
# shader type before the name). Generated from nif.xml inheritance.
NI_OBJECT_NET_TYPES = frozenset(
    """
    AvoidNode BSBlastNode BSDamageStage BSDebrisNode BSDistantObjectInstancedNode
    BSDistantTreeShaderProperty BSDynamicTriShape BSEffectShaderProperty
    BSFadeNode BSGeometry BSLODTriShape BSLeafAnimNode BSLightingShaderProperty
    BSMasterParticleSystem BSMeshLODTriShape BSMultiBoundNode BSOrderedNode
    BSRangeNode BSSegmentedTriShape BSShaderNoLightingProperty
    BSShaderPPLightingProperty BSShaderProperty BSSkyShaderProperty
    BSStripParticleSystem BSSubIndexTriShape BSTreeNode BSTriShape BSValueNode
    BSWaterShaderProperty BSWeakReferenceNode CsNiNode DistantLODShaderProperty
    FxButton FxRadioButton FxWidget HairShaderProperty JPSJigsawNode
    Lighting30ShaderProperty NiAlphaProperty NiAmbientLight NiAutoNormalParticles
    NiBSAnimationNode NiBSParticleNode NiBezierMesh NiBillboardNode NiBone
    NiCamera NiClod NiCollisionSwitch NiDirectionalLight NiDitherProperty
    NiEnvMappedTriShape NiFogProperty NiLODNode NiLines NiMaterialProperty
    NiMesh NiMeshHWInstance NiMeshParticleSystem NiMultiTextureProperty NiNode
    NiPSMeshParticleSystem NiPSParticleSystem NiParticleMeshes NiParticleSystem
    NiParticles NiPhysXPSParticleSystem NiPhysXPSParticleSystemProp NiPhysXProp
    NiPhysXScene NiPointLight NiPortal NiRimLightProperty NiRoom NiRoomGroup
    NiRotatingParticles NiScreenElements NiSequenceStreamHelper NiShadeProperty
    NiSortAdjustNode NiSourceCubeMap NiSourceTexture NiSpecularProperty
    NiSpotLight NiStencilProperty NiSwitchNode NiTextureEffect
    NiTextureModeProperty NiTextureProperty NiTexturingProperty
    NiTransparentProperty NiTriShape NiTriStrips NiVertexColorProperty NiWall
    NiWireframeProperty NiYAMaterialProperty NiZBufferProperty
    RibbonParticleSystem RootCollisionNode SkyShaderProperty
    TallGrassShaderProperty TileShaderProperty VolumetricFogShaderProperty
    WaterShaderProperty
    """.split()
)

# ---------------------------------------------------------------------------
# Binary reader helpers
# ---------------------------------------------------------------------------


def _decode_text(raw: bytes) -> str:
    if b"\x00" in raw:
        raw = raw.split(b"\x00", 1)[0]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", "replace")


class _Reader:
    __slots__ = ("data", "pos", "end")

    def __init__(self, data: bytes, pos: int = 0, end: int | None = None):
        self.data = data
        self.pos = pos
        self.end = len(data) if end is None else end

    def remaining(self) -> int:
        return self.end - self.pos

    def _take(self, size: int) -> bytes:
        if self.pos + size > self.end:
            raise NifError(
                f"read past end: need {size} bytes, have {self.remaining()}"
            )
        chunk = self.data[self.pos : self.pos + size]
        self.pos += size
        return chunk

    def take(self, size: int) -> bytes:
        return self._take(size)

    def _unpack(self, fmt: str, size: int) -> Any:
        if self.pos + size > self.end:
            raise NifError(
                f"read past end: need {size} bytes, have {self.remaining()}"
            )
        value = struct.unpack_from(fmt, self.data, self.pos)[0]
        self.pos += size
        return value

    def u8(self) -> int:
        return self._unpack("<B", 1)

    def u16(self) -> int:
        return self._unpack("<H", 2)

    def u32(self) -> int:
        return self._unpack("<I", 4)

    def u64(self) -> int:
        return self._unpack("<Q", 8)

    def i32(self) -> int:
        return self._unpack("<i", 4)

    def f32(self) -> float | str:
        value = struct.unpack_from("<f", self.data, self.pos)[0] if self.pos + 4 <= self.end else None
        if value is None:
            raise NifError("read past end: need 4 bytes")
        self.pos += 4
        if math.isnan(value) or math.isinf(value):
            return str(value)
        return round(value, 6)

    def bool_(self) -> bool:
        return self.u8() != 0

    def ref(self) -> int | None:
        value = self.i32()
        return value if value >= 0 else None

    def sized_string(self) -> str:
        size = self.u32()
        if size > 2_000_000:
            raise NifError(f"string length {size} is unreasonable")
        return _decode_text(self._take(size))


def _string_at(strings: list[str], index: int | None) -> str | None:
    if index is None or index < 0 or index >= len(strings):
        return None
    return strings[index]


def _enum_name(table: dict[int, str], value: int) -> str | int:
    return table.get(value, value)


def _flags(value: int, names: tuple[str, ...]) -> dict:
    active = [name for bit, name in enumerate(names) if (value >> bit) & 1]
    return {"raw": f"0x{value & 0xFFFFFFFF:08X}", "active": active}


def _vec2(r: _Reader) -> dict:
    return {"u": r.f32(), "v": r.f32()}


def _vec2_list(r: _Reader) -> list:
    return [r.f32(), r.f32()]


def _vec3(r: _Reader) -> list:
    return [r.f32(), r.f32(), r.f32()]


def _vec4(r: _Reader) -> list:
    return [r.f32(), r.f32(), r.f32(), r.f32()]


# ---------------------------------------------------------------------------
# Block parsers
# ---------------------------------------------------------------------------


def _parse_ni_object_net(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {}
    name = _string_at(strings, r.ref())
    if name:
        d["name"] = name
    count = r.u32()
    if count > 4096:
        raise NifError(f"extra data count {count} is unreasonable")
    if count:
        extras = [r.ref() for _ in range(count)]
        if any(item is not None for item in extras):
            d["extraData"] = extras
    controller = r.ref()
    if controller is not None:
        d["controller"] = controller
    return d


def _parse_time_controller(r: _Reader) -> dict:
    d: dict[str, Any] = {}
    next_controller = r.ref()
    if next_controller is not None:
        d["nextController"] = next_controller
    d["flags"] = r.u16()
    d["frequency"] = r.f32()
    d["phase"] = r.f32()
    d["startTime"] = r.f32()
    d["stopTime"] = r.f32()
    target = r.ref()
    if target is not None:
        d["target"] = target
    return d


def _parse_float_interp_controller(r: _Reader) -> dict:
    d = _parse_time_controller(r)
    interpolator = r.ref()
    if interpolator is not None:
        d["interpolator"] = interpolator
    return d


def _parse_texture_transform_controller(r: _Reader, strings: list[str]) -> dict:
    d = _parse_float_interp_controller(r)
    d["shaderMap"] = r.bool_()
    d["textureSlot"] = _enum_name(TEX_TYPE, r.u32())
    d["operation"] = _enum_name(TRANSFORM_MEMBER, r.u32())
    return d


def _parse_effect_float_controller(r: _Reader, strings: list[str]) -> dict:
    d = _parse_float_interp_controller(r)
    d["controlledVariable"] = _enum_name(EFFECT_SHADER_CONTROLLED_VARIABLE, r.u32())
    return d


def _parse_lighting_float_controller(r: _Reader, strings: list[str]) -> dict:
    d = _parse_float_interp_controller(r)
    d["controlledVariable"] = _enum_name(LIGHTING_SHADER_CONTROLLED_FLOAT, r.u32())
    return d


def _parse_lighting_ushort_controller(r: _Reader, strings: list[str]) -> dict:
    d = _parse_float_interp_controller(r)
    d["controlledVariable"] = _enum_name(LIGHTING_SHADER_CONTROLLED_USHORT, r.u32())
    return d


def _parse_effect_color_controller(r: _Reader, strings: list[str]) -> dict:
    d = _parse_float_interp_controller(r)
    d["controlledColor"] = _enum_name(EFFECT_SHADER_CONTROLLED_COLOR, r.u32())
    return d


def _parse_lighting_color_controller(r: _Reader, strings: list[str]) -> dict:
    d = _parse_float_interp_controller(r)
    d["controlledColor"] = _enum_name(LIGHTING_SHADER_CONTROLLED_COLOR, r.u32())
    return d


def _parse_float_interpolator(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {"value": r.f32()}
    data = r.ref()
    if data is not None:
        d["data"] = data
    return d


def _parse_key_group_float(r: _Reader) -> dict:
    num_keys = r.u32()
    if num_keys > 1_000_000:
        raise NifError(f"key count {num_keys} is unreasonable")
    out: dict[str, Any] = {"numKeys": num_keys}
    if num_keys == 0:
        return out
    interp = r.u32()
    out["interpolation"] = _enum_name(KEY_TYPE, interp)
    keys: list[dict] = []
    for _ in range(num_keys):
        key: dict[str, Any] = {"time": r.f32(), "value": r.f32()}
        if interp == 2:
            key["forward"] = r.f32()
            key["backward"] = r.f32()
        elif interp == 3:
            key["tbc"] = [r.f32(), r.f32(), r.f32()]
        keys.append(key)
    out["keys"] = keys
    return out


def _parse_float_data(r: _Reader, strings: list[str]) -> dict:
    return _parse_key_group_float(r)


def _parse_float_extra_data(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {}
    name = _string_at(strings, r.ref())
    if name:
        d["name"] = name
    d["value"] = r.f32()
    return d


def _parse_float_extra_data_controller(r: _Reader, strings: list[str]) -> dict:
    d = _parse_float_interp_controller(r)
    name = _string_at(strings, r.ref())
    if name:
        d["extraDataName"] = name
    return d


def _parse_uv_controller(r: _Reader, strings: list[str]) -> dict:
    d = _parse_time_controller(r)
    d["uvSet"] = r.u16()
    data = r.ref()
    if data is not None:
        d["data"] = data
    return d


def _parse_uv_data(r: _Reader, strings: list[str]) -> dict:
    return {
        "uTranslation": _parse_key_group_float(r),
        "vTranslation": _parse_key_group_float(r),
        "uScale": _parse_key_group_float(r),
        "vScale": _parse_key_group_float(r),
    }


def _parse_lighting_shader_property(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {}
    shader_type = r.u32()
    d["shaderType"] = _enum_name(BS_LIGHTING_SHADER_TYPE, shader_type)
    d.update(_parse_ni_object_net(r, strings))
    d["shaderFlags1"] = _flags(r.u32(), SKYRIM_SHADER_FLAGS1)
    d["shaderFlags2"] = _flags(r.u32(), SKYRIM_SHADER_FLAGS2)
    d["uvOffset"] = _vec2(r)
    d["uvScale"] = _vec2(r)
    texture_set = r.ref()
    if texture_set is not None:
        d["textureSet"] = texture_set
    d["emissiveColor"] = _vec3(r)
    d["emissiveMultiple"] = r.f32()
    d["textureClampMode"] = _enum_name(TEX_CLAMP_MODE, r.u32())
    d["alpha"] = r.f32()
    d["refractionStrength"] = r.f32()
    d["glossiness"] = r.f32()
    d["specularColor"] = _vec3(r)
    d["specularStrength"] = r.f32()
    d["lightingEffect1"] = r.f32()
    d["lightingEffect2"] = r.f32()

    # Shader-type-specific tail. A short tail keeps the defaults.
    if shader_type == 1 and r.remaining() >= 4:
        d["environmentMapScale"] = r.f32()
    elif shader_type == 5 and r.remaining() >= 12:
        d["skinTintColor"] = _vec3(r)
    elif shader_type == 6 and r.remaining() >= 12:
        d["hairTintColor"] = _vec3(r)
    elif shader_type == 7 and r.remaining() >= 8:
        d["parallaxMaxPasses"] = r.f32()
        d["parallaxScale"] = r.f32()
    elif shader_type == 11 and r.remaining() >= 20:
        d["parallaxInnerLayerThickness"] = r.f32()
        d["parallaxRefractionScale"] = r.f32()
        d["parallaxInnerLayerTextureScale"] = _vec2(r)
        d["parallaxEnvmapStrength"] = r.f32()
    elif shader_type in (10, 14) and r.remaining() >= 16:
        d["sparkleParameters"] = _vec4(r)
    elif shader_type == 16 and r.remaining() >= 28:
        d["eyeCubemapScale"] = r.f32()
        d["leftEyeReflectionCenter"] = _vec3(r)
        d["rightEyeReflectionCenter"] = _vec3(r)
    return d


def _parse_effect_shader_property(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {}
    d.update(_parse_ni_object_net(r, strings))
    d["shaderFlags1"] = _flags(r.u32(), SKYRIM_SHADER_FLAGS1)
    d["shaderFlags2"] = _flags(r.u32(), SKYRIM_SHADER_FLAGS2)
    d["uvOffset"] = _vec2(r)
    d["uvScale"] = _vec2(r)
    d["sourceTexture"] = r.sized_string()
    d["textureClampMode"] = _enum_name(TEX_CLAMP_MODE, r.u8())
    d["lightingInfluence"] = r.u8()
    d["envMapMinLod"] = r.u8()
    r.u8()  # unused byte
    d["falloffStartAngle"] = r.f32()
    d["falloffStopAngle"] = r.f32()
    d["falloffStartOpacity"] = r.f32()
    d["falloffStopOpacity"] = r.f32()
    d["baseColor"] = _vec4(r)
    d["baseColorScale"] = r.f32()
    d["softFalloffDepth"] = r.f32()
    d["greyscaleTexture"] = r.sized_string()
    return d


def _parse_water_shader_property(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {}
    d.update(_parse_ni_object_net(r, strings))
    d["shaderFlags1"] = _flags(r.u32(), SKYRIM_SHADER_FLAGS1)
    d["shaderFlags2"] = _flags(r.u32(), SKYRIM_SHADER_FLAGS2)
    d["uvOffset"] = _vec2(r)
    d["uvScale"] = _vec2(r)
    d["waterShaderFlags"] = _flags(r.u32(), WATER_SHADER_FLAGS)
    return d


def _parse_sky_shader_property(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {}
    d.update(_parse_ni_object_net(r, strings))
    d["shaderFlags1"] = _flags(r.u32(), SKYRIM_SHADER_FLAGS1)
    d["shaderFlags2"] = _flags(r.u32(), SKYRIM_SHADER_FLAGS2)
    d["uvOffset"] = _vec2(r)
    d["uvScale"] = _vec2(r)
    d["sourceTexture"] = r.sized_string()
    d["skyObjectType"] = _enum_name(SKY_OBJECT_TYPE, r.u32())
    return d


def _parse_shader_texture_set(r: _Reader, strings: list[str]) -> dict:
    count = r.u32()
    if count > 64:
        raise NifError(f"texture count {count} is unreasonable")
    return {"textures": [r.sized_string() for _ in range(count)]}


# ---------------------------------------------------------------------------
# Geometry blocks (BSTriShape family)
# ---------------------------------------------------------------------------

VERTEX_ATTRIBUTE_NAMES = {
    0: "Vertex",
    1: "UVs",
    2: "UVs_2",
    3: "Normals",
    4: "Tangents",
    5: "Vertex_Colors",
    6: "Skinned",
    7: "Land_Data",
    8: "Eye_Data",
    9: "Instance",
    10: "Full_Precision",
}

GEOMETRY_BLOCK_TYPES = frozenset(
    {
        "BSTriShape",
        "BSDynamicTriShape",
        "BSSubIndexTriShape",
        "NiTriShape",
        "BSLODTriShape",
    }
)

# Scene-graph node types. Each block starts with the NiAVObject fields, then
# the NiNode children and effects arrays. Derived node types may add trailing
# fields after the base NiNode prefix.
NODE_BLOCK_TYPES = frozenset(
    """
    AvoidNode BSBlastNode BSDamageStage BSDebrisNode BSDistantObjectInstancedNode
    BSFadeNode BSLeafAnimNode BSMasterParticleSystem BSMultiBoundNode BSOrderedNode
    BSRangeNode BSTreeNode BSValueNode CsNiNode FxButton FxRadioButton FxWidget
    JPSJigsawNode NiBSAnimationNode NiBSParticleNode NiBillboardNode NiBone
    NiCollisionSwitch NiLODNode NiNode NiRoom NiRoomGroup NiSortAdjustNode
    NiSwitchNode NiWall RootCollisionNode
    """.split()
)

GEOMETRY_ARRAY_KEYS = (
    "positions",
    "uvs",
    "normals",
    "tangents",
    "colors",
    "skinWeights",
    "skinBones",
    "triangles",
)


def _attr_names(attrs: int) -> list[str]:
    return [
        name
        for bit, name in sorted(VERTEX_ATTRIBUTE_NAMES.items())
        if attrs & (1 << bit)
    ]


def _finite_float(value: float, label: str) -> float:
    if math.isnan(value) or math.isinf(value):
        raise NifError(f"non-finite {label} in geometry data")
    return round(value, 6)


def _norm_signed(byte: int) -> float:
    return round((byte / 255.0) * 2.0 - 1.0, 6)


def _vertex_layout(attrs: int) -> tuple[dict[str, int], int]:
    layout: dict[str, int] = {}
    offset = 0
    if attrs & 0x001:
        layout["position"] = offset
        offset += 16
    if attrs & 0x002:
        layout["uv"] = offset
        offset += 4
    if attrs & 0x004:
        layout["uv2"] = offset
        offset += 4
    if attrs & 0x008:
        layout["normal"] = offset
        offset += 4
    if attrs & 0x010:
        if not attrs & 0x008:
            raise NifError("vertex attributes set Tangents without Normals")
        layout["tangent"] = offset
        offset += 4
    if attrs & 0x020:
        layout["color"] = offset
        offset += 4
    if attrs & 0x040:
        layout["skin"] = offset
        offset += 12
    if attrs & 0x080:
        raise NifError("vertex attribute Land_Data is not supported")
    if attrs & 0x100:
        layout["eye"] = offset
        offset += 4
    if attrs & 0x200:
        raise NifError("vertex attribute Instance is not supported")
    return layout, offset


def _read_geometry_data(
    raw_data: bytes,
    vertex_count: int,
    stride: int,
    layout: dict[str, int],
    triangles: int,
    want: frozenset[str],
) -> dict:
    result: dict[str, Any] = {}
    positions = [] if "positions" in want and "position" in layout else None
    uvs = [] if "uvs" in want and "uv" in layout else None
    normals = [] if "normals" in want and "normal" in layout else None
    tangents = [] if "tangents" in want and "tangent" in layout else None
    colors = [] if "colors" in want and "color" in layout else None
    skin_weights = [] if "skin" in want and "skin" in layout else None
    skin_bones = [] if "skin" in want and "skin" in layout else None

    has_bounds = vertex_count > 0 and "position" in layout
    bounds_min = [math.inf, math.inf, math.inf]
    bounds_max = [-math.inf, -math.inf, -math.inf]
    for index in range(vertex_count):
        base = index * stride
        if "position" in layout:
            x, y, z = struct.unpack_from("<3f", raw_data, base + layout["position"])
            x = _finite_float(x, "vertex x")
            y = _finite_float(y, "vertex y")
            z = _finite_float(z, "vertex z")
            if has_bounds:
                if x < bounds_min[0]:
                    bounds_min[0] = x
                if y < bounds_min[1]:
                    bounds_min[1] = y
                if z < bounds_min[2]:
                    bounds_min[2] = z
                if x > bounds_max[0]:
                    bounds_max[0] = x
                if y > bounds_max[1]:
                    bounds_max[1] = y
                if z > bounds_max[2]:
                    bounds_max[2] = z
            if positions is not None:
                positions.append([x, y, z])
        if uvs is not None:
            u, v = struct.unpack_from("<2e", raw_data, base + layout["uv"])
            uvs.append([_finite_float(u, "uv u"), _finite_float(v, "uv v")])
        if normals is not None:
            off = base + layout["normal"]
            normals.append(
                [
                    _norm_signed(raw_data[off]),
                    _norm_signed(raw_data[off + 1]),
                    _norm_signed(raw_data[off + 2]),
                ]
            )
        if tangents is not None:
            off = base + layout["tangent"]
            tangents.append(
                [
                    _norm_signed(raw_data[off]),
                    _norm_signed(raw_data[off + 1]),
                    _norm_signed(raw_data[off + 2]),
                ]
            )
        if colors is not None:
            off = base + layout["color"]
            colors.append(
                [
                    round(raw_data[off] / 255.0, 6),
                    round(raw_data[off + 1] / 255.0, 6),
                    round(raw_data[off + 2] / 255.0, 6),
                    round(raw_data[off + 3] / 255.0, 6),
                ]
            )
        if skin_weights is not None:
            off = base + layout["skin"]
            w0, w1, w2, w3 = struct.unpack_from("<4e", raw_data, off)
            skin_weights.append(
                [
                    _finite_float(w0, "bone weight"),
                    _finite_float(w1, "bone weight"),
                    _finite_float(w2, "bone weight"),
                    _finite_float(w3, "bone weight"),
                ]
            )
            skin_bones.append(
                [
                    raw_data[off + 8],
                    raw_data[off + 9],
                    raw_data[off + 10],
                    raw_data[off + 11],
                ]
            )
    if positions is not None:
        result["positions"] = positions
    if uvs is not None:
        result["uvs"] = uvs
    if normals is not None:
        result["normals"] = normals
    if tangents is not None:
        result["tangents"] = tangents
    if colors is not None:
        result["colors"] = colors
    if skin_weights is not None:
        result["skinWeights"] = skin_weights
        result["skinBones"] = skin_bones
    if has_bounds:
        result["bounds"] = {
            "min": [round(value, 6) for value in bounds_min],
            "max": [round(value, 6) for value in bounds_max],
            "size": [
                round(bounds_max[i] - bounds_min[i], 6) for i in range(3)
            ],
        }
    if triangles:
        start = stride * vertex_count
        tri_bytes = raw_data[start : start + triangles * 6]
        indices = array("H")
        indices.frombytes(tri_bytes)
        if sys.byteorder != "little":
            indices.byteswap()
        if vertex_count <= 0 or max(indices) >= vertex_count:
            raise NifError("triangle index is out of range")
        if "triangles" in want:
            result["triangles"] = [
                [indices[i], indices[i + 1], indices[i + 2]]
                for i in range(0, len(indices), 3)
            ]
    return result


def _parse_ni_av_object(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = _parse_ni_object_net(r, strings)
    flags = r.u32()
    d["flags"] = flags
    translation = _vec3(r)
    rotation = [r.f32() for _ in range(9)]
    scale = r.f32()
    collision = r.ref()
    if any(value != 0 for value in translation):
        d["translation"] = translation
    if rotation != [1.0, 0, 0, 0, 1.0, 0, 0, 0, 1.0]:
        d["rotation"] = rotation
    if scale != 1.0:
        d["scale"] = scale
    if collision is not None:
        d["collision"] = collision
    return d


def _parse_ni_node(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = _parse_ni_av_object(r, strings)
    child_count = r.u32()
    if child_count > 100_000:
        raise NifError(f"child count {child_count} is unreasonable")
    children = [ref for ref in (r.ref() for _ in range(child_count)) if ref is not None]
    if children:
        d["children"] = children
    effect_count = r.u32()
    if effect_count > 100_000:
        raise NifError(f"effect count {effect_count} is unreasonable")
    effects = [ref for ref in (r.ref() for _ in range(effect_count)) if ref is not None]
    if effects:
        d["effects"] = effects
    return d


def _parse_tri_shape_base(
    r: _Reader,
    strings: list[str],
    want: frozenset[str],
    scan_data: bool,
) -> dict:
    d: dict[str, Any] = _parse_ni_av_object(r, strings)
    sphere_center = _vec3(r)
    sphere_radius = r.f32()
    d["boundingSphere"] = {"center": sphere_center, "radius": sphere_radius}
    skin = r.ref()
    shader = r.ref()
    alpha = r.ref()
    if skin is not None:
        d["skin"] = skin
    if shader is not None:
        d["shader"] = shader
    if alpha is not None:
        d["alphaProperty"] = alpha
    vertex_desc = r.u64()
    triangles = r.u16()
    vertices = r.u16()
    data_size = r.u32()
    stride = (vertex_desc & 0xF) * 4
    attrs = (vertex_desc >> 44) & 0xFFF
    d["vertexDesc"] = f"0x{vertex_desc:016X}"
    d["vertexSize"] = stride
    d["vertexAttributes"] = _attr_names(attrs)
    d["triangleCount"] = triangles
    d["vertexCount"] = vertices
    d["dataSize"] = data_size
    if data_size > 0:
        layout, layout_size = _vertex_layout(attrs)
        if stride <= 0:
            raise NifError("vertex data size field is zero")
        if layout_size != stride:
            raise NifError(
                f"vertex layout needs {layout_size} bytes but stride is {stride} "
                f"(attributes 0x{attrs:X})"
            )
        expected = stride * vertices + 6 * triangles
        actual_size = data_size
        if data_size != expected:
            # Some community-edited NIFs keep a stale or garbage data size
            # word. Trust the descriptor-derived size when the block has room.
            if expected > 0 and expected <= r.remaining():
                actual_size = expected
            else:
                raise NifError(
                    f"data size {data_size} does not match stride * vertices + "
                    f"6 * triangles ({expected})"
                )
        raw_data = r.take(actual_size)
        if scan_data:
            d.update(
                _read_geometry_data(
                    raw_data, vertices, stride, layout, triangles, want
                )
            )
    # Skyrim SE stores a particle data size word after the triangles. Stream 83
    # files may end after the triangles instead, so only read it when present.
    if r.remaining() >= 4:
        particle_size = r.u32()
        if particle_size:
            # The size word counts 6 bytes per vertex plus 3 bytes per triangle.
            # The stored particle block is twice that size: vertices, normals,
            # then triangle indices.
            particle_bytes = particle_size * 2
            if particle_bytes > r.remaining():
                raise NifError(
                    f"particle data size {particle_size} exceeds the remaining "
                    f"{r.remaining()} bytes"
                )
            d["particleDataSize"] = particle_size
            r.take(particle_bytes)
    return d


def _parse_bstri_shape(
    r: _Reader, strings: list[str], want: frozenset[str], scan_data: bool
) -> dict:
    return _parse_tri_shape_base(r, strings, want, scan_data)


def _parse_dynamic_tri_shape(
    r: _Reader, strings: list[str], want: frozenset[str], scan_data: bool
) -> dict:
    d = _parse_tri_shape_base(r, strings, want, scan_data)
    dynamic_size = r.u32()
    if dynamic_size % 16 != 0:
        raise NifError(f"dynamic data size {dynamic_size} is not a multiple of 16")
    dynamic_count = dynamic_size // 16
    if dynamic_count > 5_000_000:
        raise NifError(f"dynamic vertex count {dynamic_count} is unreasonable")
    vertex_count = int(d.get("vertexCount", 0))
    if dynamic_size and vertex_count and dynamic_count != vertex_count:
        raise NifError(
            f"dynamic vertex count {dynamic_count} does not match vertex count {vertex_count}"
        )
    d["dynamicDataSize"] = dynamic_size
    if dynamic_size and not scan_data:
        r.take(dynamic_size)
        if dynamic_count:
            d["dynamicVertexCount"] = dynamic_count
        return d
    if dynamic_size:
        raw = r.take(dynamic_size)
        positions = [] if "positions" in want and "positions" not in d else None
        bounds_min = [math.inf, math.inf, math.inf]
        bounds_max = [-math.inf, -math.inf, -math.inf]
        for index in range(dynamic_count):
            x, y, z, w = struct.unpack_from("<4f", raw, index * 16)
            x = _finite_float(x, "dynamic vertex x")
            y = _finite_float(y, "dynamic vertex y")
            z = _finite_float(z, "dynamic vertex z")
            _finite_float(w, "dynamic vertex w")
            if x < bounds_min[0]:
                bounds_min[0] = x
            if y < bounds_min[1]:
                bounds_min[1] = y
            if z < bounds_min[2]:
                bounds_min[2] = z
            if x > bounds_max[0]:
                bounds_max[0] = x
            if y > bounds_max[1]:
                bounds_max[1] = y
            if z > bounds_max[2]:
                bounds_max[2] = z
            if positions is not None:
                positions.append([x, y, z])
        if positions is not None:
            d["positions"] = positions
        if dynamic_count:
            d["dynamicVertexCount"] = dynamic_count
        if "bounds" not in d and dynamic_count:
            d["bounds"] = {
                "min": [round(value, 6) for value in bounds_min],
                "max": [round(value, 6) for value in bounds_max],
                "size": [
                    round(bounds_max[i] - bounds_min[i], 6) for i in range(3)
                ],
            }
    return d


def _parse_subindex_tri_shape(
    r: _Reader, strings: list[str], want: frozenset[str], scan_data: bool
) -> dict:
    d = _parse_tri_shape_base(r, strings, want, scan_data)
    num_segments = r.u32()
    if num_segments > 100_000:
        raise NifError(f"segment count {num_segments} is unreasonable")
    d["numSegments"] = num_segments
    segments: list[dict] = []
    for _ in range(num_segments):
        flags = r.u8()
        start_index = r.u32()
        num_primitives = r.u32()
        if len(segments) < 512:
            segments.append(
                {
                    "flags": flags,
                    "startIndex": start_index,
                    "numPrimitives": num_primitives,
                }
            )
    if segments:
        d["segments"] = segments
    if num_segments > 512:
        d["segmentsTruncated"] = True
    return d


def _parse_ni_tri_shape(
    r: _Reader,
    strings: list[str],
    want: frozenset[str],
    scan_data: bool,
    is_lod: bool = False,
) -> dict:
    d: dict[str, Any] = _parse_ni_av_object(r, strings)
    geometry_data = r.ref()
    if geometry_data is not None:
        d["geometryData"] = geometry_data
    skin = r.ref()
    if skin is not None:
        d["skin"] = skin
    num_materials = r.u32()
    if num_materials > 1024:
        raise NifError(f"material count {num_materials} is unreasonable")
    materials = []
    for _ in range(num_materials):
        material_name = _string_at(strings, r.ref())
        material_extra = r.i32()
        if len(materials) < 64:
            materials.append({"name": material_name, "extra": material_extra})
    if materials:
        d["materials"] = materials
    active_material = r.i32()
    r.bool_()  # material needs update
    if active_material not in (0, -1) and num_materials:
        d["activeMaterial"] = active_material
    shader = r.ref()
    alpha = r.ref()
    if shader is not None:
        d["shader"] = shader
    if alpha is not None:
        d["alphaProperty"] = alpha
    if is_lod:
        d["lodSizes"] = [r.u32(), r.u32(), r.u32()]
    return d


def _parse_ni_tri_shape_data(
    r: _Reader, strings: list[str], want: frozenset[str], scan_data: bool
) -> dict:
    d: dict[str, Any] = {}
    group_id = r.u32()
    vertex_count = r.u16()
    keep_flags = r.u8()
    compress_flags = r.u8()
    has_vertices = r.bool_()
    d["vertexCount"] = vertex_count
    positions = [] if "positions" in want else None
    bounds_min = [math.inf, math.inf, math.inf]
    bounds_max = [-math.inf, -math.inf, -math.inf]
    has_bounds = False
    if has_vertices:
        size = vertex_count * 12
        if size > r.remaining():
            raise NifError("vertex array exceeds the NiTriShapeData block")
        vertex_bytes = r.take(size)
        if scan_data:
            has_bounds = True
            for index in range(vertex_count):
                x, y, z = struct.unpack_from("<3f", vertex_bytes, index * 12)
                x = _finite_float(x, "vertex x")
                y = _finite_float(y, "vertex y")
                z = _finite_float(z, "vertex z")
                if x < bounds_min[0]:
                    bounds_min[0] = x
                if y < bounds_min[1]:
                    bounds_min[1] = y
                if z < bounds_min[2]:
                    bounds_min[2] = z
                if x > bounds_max[0]:
                    bounds_max[0] = x
                if y > bounds_max[1]:
                    bounds_max[1] = y
                if z > bounds_max[2]:
                    bounds_max[2] = z
                if positions is not None:
                    positions.append([x, y, z])
    if positions is not None:
        d["positions"] = positions
    data_flags = r.u16()
    r.u32()  # material CRC
    d["geometryDataFlags"] = f"0x{data_flags:04X}"
    has_normals = r.bool_()
    if has_normals:
        size = vertex_count * 12
        if size > r.remaining():
            raise NifError("normal array exceeds the NiTriShapeData block")
        normal_bytes = r.take(size)
        if scan_data and "normals" in want:
            normals = []
            for index in range(vertex_count):
                x, y, z = struct.unpack_from("<3f", normal_bytes, index * 12)
                normals.append(
                    [
                        _finite_float(x, "normal x"),
                        _finite_float(y, "normal y"),
                        _finite_float(z, "normal z"),
                    ]
                )
            d["normals"] = normals
    tangents_present = has_normals and bool(data_flags & 0x1000)
    if tangents_present:
        size = vertex_count * 12
        if size * 2 > r.remaining():
            raise NifError("tangent arrays exceed the NiTriShapeData block")
        tangent_bytes = r.take(size)
        r.take(size)  # bitangents
        if scan_data and "tangents" in want:
            tangents = []
            for index in range(vertex_count):
                x, y, z = struct.unpack_from("<3f", tangent_bytes, index * 12)
                tangents.append(
                    [
                        _finite_float(x, "tangent x"),
                        _finite_float(y, "tangent y"),
                        _finite_float(z, "tangent z"),
                    ]
                )
            d["tangents"] = tangents
    sphere_center = _vec3(r)
    sphere_radius = r.f32()
    d["boundingSphere"] = {"center": sphere_center, "radius": sphere_radius}
    has_colors = r.bool_()
    if has_colors:
        size = vertex_count * 16
        if size > r.remaining():
            raise NifError("color array exceeds the NiTriShapeData block")
        color_bytes = r.take(size)
        if scan_data and "colors" in want:
            colors = []
            for index in range(vertex_count):
                values = struct.unpack_from("<4f", color_bytes, index * 16)
                colors.append(
                    [_finite_float(value, "vertex color") for value in values]
                )
            d["colors"] = colors
    uv_count = 1 if (data_flags & 1) else 0
    if uv_count:
        size = vertex_count * 8
        if size > r.remaining():
            raise NifError("UV array exceeds the NiTriShapeData block")
        uv_bytes = r.take(size)
        if scan_data and "uvs" in want:
            uvs = []
            for index in range(vertex_count):
                u, v = struct.unpack_from("<2f", uv_bytes, index * 8)
                uvs.append([_finite_float(u, "uv u"), _finite_float(v, "uv v")])
            d["uvs"] = uvs
    r.u16()  # consistency flags
    r.ref()  # additional data
    triangle_count = r.u16()
    d["triangleCount"] = triangle_count
    r.u32()  # triangle point count
    has_triangles = r.bool_()
    if has_triangles:
        size = triangle_count * 6
        if size > r.remaining():
            raise NifError("triangle array exceeds the NiTriShapeData block")
        triangle_bytes = r.take(size)
        if scan_data:
            indices = array("H")
            indices.frombytes(triangle_bytes)
            if sys.byteorder != "little":
                indices.byteswap()
            if vertex_count <= 0 or max(indices) >= vertex_count:
                raise NifError("triangle index is out of range")
            if "triangles" in want:
                d["triangles"] = [
                    [indices[index], indices[index + 1], indices[index + 2]]
                    for index in range(0, len(indices), 3)
                ]
    match_group_count = r.u16()
    if match_group_count > 100_000:
        raise NifError(f"match group count {match_group_count} is unreasonable")
    for _ in range(match_group_count):
        count = r.u16()
        if count * 2 > r.remaining():
            raise NifError("match group exceeds the NiTriShapeData block")
        r.take(count * 2)
    attributes = []
    if has_vertices:
        attributes.append("Vertex")
    if uv_count:
        attributes.append("UVs")
    if has_normals:
        attributes.append("Normals")
    if tangents_present:
        attributes.append("Tangents")
    if has_colors:
        attributes.append("Vertex_Colors")
    d["vertexAttributes"] = attributes
    if has_bounds:
        d["bounds"] = {
            "min": [round(value, 6) for value in bounds_min],
            "max": [round(value, 6) for value in bounds_max],
            "size": [
                round(bounds_max[i] - bounds_min[i], 6) for i in range(3)
            ],
        }
    return d


# ---------------------------------------------------------------------------
# Skinning blocks (NiSkinInstance, NiSkinData, NiSkinPartition)
# ---------------------------------------------------------------------------

SKIN_INSTANCE_BLOCK_TYPES = frozenset(
    {"NiSkinInstance", "BSDismemberSkinInstance"}
)
SKIN_BLOCK_TYPES = SKIN_INSTANCE_BLOCK_TYPES | frozenset(
    {"NiSkinData", "NiSkinPartition"}
)

BODY_PART_FLAG_NAMES = {
    0: "PF_EDITOR_VISIBLE",
    8: "PF_START_NET_BONESET",
}

BODY_PART_NAMES = {
    0: "BP_TORSO",
    1: "BP_HEAD",
    2: "BP_HEAD2",
    3: "BP_LEFTARM",
    4: "BP_LEFTARM2",
    5: "BP_RIGHTARM",
    6: "BP_RIGHTARM2",
    7: "BP_LEFTLEG",
    8: "BP_LEFTLEG2",
    9: "BP_LEFTLEG3",
    10: "BP_RIGHTLEG",
    11: "BP_RIGHTLEG2",
    12: "BP_RIGHTLEG3",
    13: "BP_BRAIN",
    30: "SBP_30_HEAD",
    31: "SBP_31_HAIR",
    32: "SBP_32_BODY",
    33: "SBP_33_HANDS",
    34: "SBP_34_FOREARMS",
    35: "SBP_35_AMULET",
    36: "SBP_36_RING",
    37: "SBP_37_FEET",
    38: "SBP_38_CALVES",
    39: "SBP_39_SHIELD",
    40: "SBP_40_TAIL",
    41: "SBP_41_LONGHAIR",
    42: "SBP_42_CIRCLET",
    43: "SBP_43_EARS",
    44: "SBP_44_DRAGON_BLOODHEAD_OR_MOD_MOUTH",
    45: "SBP_45_DRAGON_BLOODWINGL_OR_MOD_NECK",
    46: "SBP_46_DRAGON_BLOODWINGR_OR_MOD_CHEST_PRIMARY",
    47: "SBP_47_DRAGON_BLOODTAIL_OR_MOD_BACK",
    48: "SBP_48_MOD_MISC1",
    49: "SBP_49_MOD_PELVIS_PRIMARY",
    50: "SBP_50_DECAPITATEDHEAD",
    51: "SBP_51_DECAPITATE",
    52: "SBP_52_MOD_PELVIS_SECONDARY",
    53: "SBP_53_MOD_LEG_RIGHT",
    54: "SBP_54_MOD_LEG_LEFT",
    55: "SBP_55_MOD_FACE_JEWELRY",
    56: "SBP_56_MOD_CHEST_SECONDARY",
    57: "SBP_57_MOD_SHOULDER",
    58: "SBP_58_MOD_ARM_LEFT",
    59: "SBP_59_MOD_ARM_RIGHT",
    60: "SBP_60_MOD_MISC2",
    61: "SBP_61_FX01",
    101: "BP_SECTIONCAP_HEAD",
    102: "BP_SECTIONCAP_HEAD2",
    103: "BP_SECTIONCAP_LEFTARM",
    104: "BP_SECTIONCAP_LEFTARM2",
    105: "BP_SECTIONCAP_RIGHTARM",
    106: "BP_SECTIONCAP_RIGHTARM2",
    107: "BP_SECTIONCAP_LEFTLEG",
    108: "BP_SECTIONCAP_LEFTLEG2",
    109: "BP_SECTIONCAP_LEFTLEG3",
    110: "BP_SECTIONCAP_RIGHTLEG",
    111: "BP_SECTIONCAP_RIGHTLEG2",
    112: "BP_SECTIONCAP_RIGHTLEG3",
    113: "BP_SECTIONCAP_BRAIN",
    130: "SBP_130_HEAD",
    131: "SBP_131_HAIR",
    132: "SBP_132_HAIR",
    141: "SBP_141_LONGHAIR",
    142: "SBP_142_CIRCLET",
    143: "SBP_143_EARS",
    150: "SBP_150_DECAPITATEDHEAD",
}

_INDEXED_FLAGS = {bit: name for bit, name in BODY_PART_FLAG_NAMES.items()}


def _indexed_flags(value: int, names: dict[int, str]) -> dict[str, Any]:
    active = [
        name for bit, name in sorted(names.items()) if value & (1 << bit)
    ]
    return {"raw": f"0x{value & 0xFFFFFFFF:08X}", "active": active}


def _parse_ni_transform(r: _Reader) -> dict[str, Any]:
    rotation = [r.f32() for _ in range(9)]
    translation = _vec3(r)
    scale = r.f32()
    d: dict[str, Any] = {}
    if any(value != 0 for value in translation):
        d["translation"] = translation
    if rotation != [1.0, 0, 0, 0, 1.0, 0, 0, 0, 1.0]:
        d["rotation"] = rotation
    if scale != 1.0:
        d["scale"] = scale
    return d


def _parse_ni_skin_instance(
    r: _Reader, strings: list[str], dismember: bool
) -> dict[str, Any]:
    d: dict[str, Any] = {}
    data_ref = r.ref()
    if data_ref is not None:
        d["skinData"] = data_ref
    partition_ref = r.ref()
    if partition_ref is not None:
        d["skinPartition"] = partition_ref
    skeleton_root = r.ref()
    if skeleton_root is not None:
        d["skeletonRoot"] = skeleton_root
    bone_count = r.u32()
    if bone_count > 100_000:
        raise NifError(f"skin bone count {bone_count} is unreasonable")
    bones = [r.ref() for _ in range(bone_count)]
    d["bones"] = bones
    if dismember:
        part_count = r.u32()
        if part_count > 100_000:
            raise NifError(f"dismember partition count {part_count} is unreasonable")
        partitions = []
        for _ in range(part_count):
            flags = r.u16()
            body_part = r.u16()
            partitions.append(
                {
                    "flags": _indexed_flags(flags, _INDEXED_FLAGS),
                    "bodyPart": body_part,
                    "bodyPartName": _enum_name(BODY_PART_NAMES, body_part),
                }
            )
        d["partitions"] = partitions
    return d


def _parse_ni_skin_data(
    r: _Reader, strings: list[str], want_weights: bool
) -> dict[str, Any]:
    d: dict[str, Any] = {}
    transform = _parse_ni_transform(r)
    if transform:
        d["skinTransform"] = transform
    bone_count = r.u32()
    if bone_count > 100_000:
        raise NifError(f"skin data bone count {bone_count} is unreasonable")
    has_weights = r.bool_()
    d["boneCount"] = bone_count
    d["hasVertexWeights"] = has_weights
    bones: list[dict[str, Any]] = []
    for _ in range(bone_count):
        bone: dict[str, Any] = {}
        bone_transform = _parse_ni_transform(r)
        if bone_transform:
            bone["skinTransform"] = bone_transform
        center = _vec3(r)
        radius = r.f32()
        bone["boundingSphere"] = {"center": center, "radius": radius}
        vertex_count = r.u16()
        bone["vertexCount"] = vertex_count
        if has_weights:
            size = vertex_count * 6
            if size > r.remaining():
                raise NifError("skin bone weights exceed the NiSkinData block")
            if want_weights:
                weights = []
                for _ in range(vertex_count):
                    vertex_index = r.u16()
                    weight = r.f32()
                    weights.append([vertex_index, weight])
                bone["vertexWeights"] = weights
            else:
                r.take(size)
        bones.append(bone)
    if bones:
        d["bones"] = bones
    return d


def _parse_ni_skin_partition(
    r: _Reader,
    strings: list[str],
    want_data: bool,
    stream: int,
) -> dict[str, Any]:
    d: dict[str, Any] = {}
    partition_count = r.u32()
    if partition_count > 100_000:
        raise NifError(f"skin partition count {partition_count} is unreasonable")
    d["partitionCount"] = partition_count
    is_sse = stream == 100
    if is_sse:
        data_size = r.u32()
        vertex_size = r.u32()
        vertex_desc = r.u64()
        d["dataSize"] = data_size
        d["vertexSize"] = vertex_size
        d["vertexDesc"] = f"0x{vertex_desc:016X}"
        attrs = (vertex_desc >> 44) & 0xFFF
        if attrs:
            d["vertexAttributes"] = _attr_names(attrs)
        if vertex_size > 0:
            d["vertexCount"] = data_size // vertex_size
        if data_size > r.remaining():
            raise NifError("skin partition vertex data exceeds the block")
        if data_size:
            r.take(data_size)
    partitions: list[dict[str, Any]] = []
    for _ in range(partition_count):
        vertex_count = r.u16()
        triangle_count = r.u16()
        bone_count = r.u16()
        strip_count = r.u16()
        weights_per_vertex = r.u16()
        entry: dict[str, Any] = {
            "vertexCount": vertex_count,
            "triangleCount": triangle_count,
            "boneCount": bone_count,
            "stripCount": strip_count,
            "weightsPerVertex": weights_per_vertex,
        }
        if bone_count:
            size = bone_count * 2
            if size > r.remaining():
                raise NifError("skin partition bones exceed the block")
            entry["bones"] = [r.u16() for _ in range(bone_count)]
        has_vertex_map = r.bool_()
        if has_vertex_map:
            size = vertex_count * 2
            if size > r.remaining():
                raise NifError("skin partition vertex map exceeds the block")
            if want_data:
                entry["vertexMap"] = [r.u16() for _ in range(vertex_count)]
            else:
                r.take(size)
        has_vertex_weights = r.bool_()
        if has_vertex_weights:
            size = vertex_count * weights_per_vertex * 4
            if size > r.remaining():
                raise NifError("skin partition weights exceed the block")
            if want_data:
                entry["vertexWeights"] = [
                    [r.f32() for _ in range(weights_per_vertex)]
                    for _ in range(vertex_count)
                ]
            else:
                r.take(size)
        strip_lengths = [r.u16() for _ in range(strip_count)]
        if strip_count:
            entry["stripLengths"] = strip_lengths
        has_faces = r.bool_()
        if has_faces:
            if strip_count:
                total = sum(strip_lengths)
                size = total * 2
                if size > r.remaining():
                    raise NifError("skin partition strips exceed the block")
                if want_data:
                    entry["strips"] = [
                        [r.u16() for _ in range(length)]
                        for length in strip_lengths
                    ]
                else:
                    r.take(size)
            else:
                size = triangle_count * 6
                if size > r.remaining():
                    raise NifError("skin partition triangles exceed the block")
                if want_data:
                    raw = r.take(size)
                    indices = array("H")
                    indices.frombytes(raw)
                    if sys.byteorder != "little":
                        indices.byteswap()
                    entry["triangles"] = [
                        [indices[i], indices[i + 1], indices[i + 2]]
                        for i in range(0, len(indices), 3)
                    ]
                else:
                    r.take(size)
        has_bone_indices = r.bool_()
        if has_bone_indices:
            size = vertex_count * weights_per_vertex
            if size > r.remaining():
                raise NifError("skin partition bone indices exceed the block")
            raw = r.take(size)
            if want_data and weights_per_vertex:
                entry["boneIndices"] = [
                    list(raw[index * weights_per_vertex : (index + 1) * weights_per_vertex])
                    for index in range(vertex_count)
                ]
        # Skyrim and SSE store LOD and shared vertex flags per partition.
        entry["lodLevel"] = r.u8()
        entry["globalVB"] = r.bool_()
        if is_sse:
            vertex_desc = r.u64()
            entry["vertexDesc"] = f"0x{vertex_desc:016X}"
            size = triangle_count * 6
            if size > r.remaining():
                raise NifError("skin partition triangle copy exceeds the block")
            r.take(size)
        partitions.append(entry)
    if partitions:
        d["partitions"] = partitions
    return d



# Collision blocks (Bethesda Havok bhk* family)
# ---------------------------------------------------------------------------


def _collision_number(value: float) -> float:
    result = round(float(value), 6)
    return 0.0 if result == 0.0 else result


def _collision_bounds(minimum: list[float], maximum: list[float]) -> dict:
    return {
        "min": [_collision_number(value) for value in minimum],
        "max": [_collision_number(value) for value in maximum],
        "size": [
            _collision_number(float(maximum[i]) - float(minimum[i]))
            for i in range(3)
        ],
    }


def _parse_havok_filter(r: _Reader) -> dict:
    layer = r.u8()
    flags = r.u8()
    group = r.u16()
    return {
        "layer": _enum_name(SKYRIM_LAYER, layer),
        "flags": flags,
        "group": group,
    }


def _parse_collision_material_value(r: _Reader) -> dict:
    value = r.u32()
    out: dict[str, Any] = {"value": value}
    name = SKYRIM_HAVOK_MATERIAL.get(value)
    if name is not None:
        out["name"] = name
    return out


def _bounded_count(r: _Reader, label: str, limit: int, stride: int = 1) -> int:
    count = r.u32()
    if count > limit:
        raise NifError(f"{label} count {count} is unreasonable")
    size = count * stride
    if size > r.remaining():
        raise NifError(f"{label} data ({size} bytes) exceeds the block")
    return count


def _read_vec4_list_bounds(r: _Reader, count: int, label: str) -> dict | None:
    if count > 5_000_000:
        raise NifError(f"{label} count {count} is unreasonable")
    size = count * 16
    if size > r.remaining():
        raise NifError(f"{label} data ({size} bytes) exceeds the block")
    if count == 0:
        return None
    raw = r.take(size)
    minimum = [math.inf, math.inf, math.inf]
    maximum = [-math.inf, -math.inf, -math.inf]
    for index in range(count):
        x, y, z, _w = struct.unpack_from("<4f", raw, index * 16)
        x = _finite_float(x, f"{label} x")
        y = _finite_float(y, f"{label} y")
        z = _finite_float(z, f"{label} z")
        for axis, value in enumerate((x, y, z)):
            if value < minimum[axis]:
                minimum[axis] = value
            if value > maximum[axis]:
                maximum[axis] = value
    return _collision_bounds(minimum, maximum)


def _collision_radius_value(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _parse_bhk_collision_object(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {}
    target = r.ref()
    if target is not None:
        d["target"] = target
    d["flags"] = r.u16()
    body = r.ref()
    if body is not None:
        d["body"] = body
    return d


def _parse_bhk_blend_collision_object(r: _Reader, strings: list[str]) -> dict:
    d = _parse_bhk_collision_object(r, strings)
    d["heirGain"] = r.f32()
    d["velGain"] = r.f32()
    return d


def _parse_bhk_world_object(r: _Reader) -> dict:
    d: dict[str, Any] = {}
    shape = r.ref()
    if shape is not None:
        d["shape"] = shape
    d["filter"] = _parse_havok_filter(r)
    r.take(4)
    d["broadPhase"] = _enum_name(BROAD_PHASE_TYPE, r.u8())
    r.take(3)
    d["property"] = {
        "data": r.u32(),
        "size": r.u32(),
        "capacityAndFlags": r.u32(),
    }
    return d


def _parse_bhk_rigid_body(r: _Reader, strings: list[str]) -> dict:
    d = _parse_bhk_world_object(r)
    d["collisionResponse"] = _enum_name(HK_RESPONSE_TYPE, r.u8())
    r.u8()
    d["contactCallbackDelay"] = r.u16()
    r.take(4)
    d["bodyFilter"] = _parse_havok_filter(r)
    r.take(4)
    d["unknownInt1"] = r.u32()
    r.u8()
    r.u8()
    d["processContactCallbackDelay"] = r.u16()
    d["translation"] = _vec4(r)
    d["rotation"] = [r.f32() for _ in range(4)]
    d["linearVelocity"] = _vec4(r)
    d["angularVelocity"] = _vec4(r)
    r.take(48)  # inertia tensor
    d["center"] = _vec4(r)
    for key in (
        "mass",
        "linearDamping",
        "angularDamping",
        "timeFactor",
        "gravityFactor",
        "friction",
        "rollingFrictionMultiplier",
        "restitution",
        "maxLinearVelocity",
        "maxAngularVelocity",
        "penetrationDepth",
    ):
        d[key] = r.f32()
    d["motionType"] = _enum_name(HK_MOTION_TYPE, r.u8())
    d["deactivatorType"] = _enum_name(HK_DEACTIVATOR_TYPE, r.u8())
    d["solverDeactivation"] = _enum_name(HK_SOLVER_DEACTIVATION, r.u8())
    d["qualityType"] = _enum_name(HK_QUALITY_TYPE, r.u8())
    d["autoRemoveLevel"] = r.u8()
    d["responseModifierFlags"] = r.u8()
    d["numShapeKeysInContactPoint"] = r.u8()
    d["forceCollidedOntoPPU"] = r.bool_()
    r.take(12)
    constraint_count = _bounded_count(r, "constraint", 4096, 4)
    constraints: list[int | None] = []
    for _ in range(constraint_count):
        constraints.append(r.ref())
    if constraints:
        d["constraints"] = constraints
    d["bodyFlags"] = r.u16()
    return d


def _parse_bhk_simple_shape_phantom(r: _Reader, strings: list[str]) -> dict:
    d = _parse_bhk_world_object(r)
    r.take(8)
    d["transform"] = [r.f32() for _ in range(16)]
    return d


def _parse_bhk_aabb_phantom(r: _Reader, strings: list[str]) -> dict:
    d = _parse_bhk_world_object(r)
    r.take(8)
    minimum = _vec4(r)
    maximum = _vec4(r)
    d["bounds"] = _collision_bounds(minimum[:3], maximum[:3])
    return d


def _parse_bhk_sphere_shape(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {
        "material": _parse_collision_material_value(r),
        "radius": r.f32(),
    }
    radius = _collision_radius_value(d["radius"])
    if radius is not None:
        d["bounds"] = _collision_bounds(
            [-abs(radius)] * 3, [abs(radius)] * 3
        )
    return d


def _parse_bhk_box_shape(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {
        "material": _parse_collision_material_value(r),
        "radius": r.f32(),
    }
    r.take(8)
    dimensions = _vec3(r)
    r.f32()  # unused float
    d["dimensions"] = dimensions
    if all(
        isinstance(value, (int, float)) and not isinstance(value, bool)
        for value in dimensions
    ):
        halves = [abs(float(value)) for value in dimensions]
        d["bounds"] = _collision_bounds(
            [-value for value in halves], halves
        )
    return d


def _parse_bhk_capsule_shape(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {
        "material": _parse_collision_material_value(r),
        "radius": r.f32(),
    }
    r.take(8)
    first_point = _vec3(r)
    first_radius = r.f32()
    second_point = _vec3(r)
    second_radius = r.f32()
    d["firstPoint"] = first_point
    d["firstRadius"] = first_radius
    d["secondPoint"] = second_point
    d["secondRadius"] = second_radius
    radii = [
        _collision_radius_value(first_radius),
        _collision_radius_value(second_radius),
    ]
    if all(
        isinstance(value, (int, float)) and not isinstance(value, bool)
        for value in (*first_point, *second_point)
    ) and all(value is not None for value in radii):
        pad = max(abs(value) for value in radii if value is not None)
        minimum = [
            min(float(first_point[i]), float(second_point[i])) - pad
            for i in range(3)
        ]
        maximum = [
            max(float(first_point[i]), float(second_point[i])) + pad
            for i in range(3)
        ]
        d["bounds"] = _collision_bounds(minimum, maximum)
    return d


def _parse_bhk_cylinder_shape(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {
        "material": _parse_collision_material_value(r),
        "radius": r.f32(),
    }
    r.take(8)
    vertex_a = _vec4(r)
    vertex_b = _vec4(r)
    cylinder_radius = r.f32()
    r.take(12)
    d["vertexA"] = vertex_a
    d["vertexB"] = vertex_b
    d["cylinderRadius"] = cylinder_radius
    radius = _collision_radius_value(cylinder_radius)
    if radius is not None:
        pad = abs(radius)
        minimum = [
            min(float(vertex_a[i]), float(vertex_b[i])) - pad for i in range(3)
        ]
        maximum = [
            max(float(vertex_a[i]), float(vertex_b[i])) + pad for i in range(3)
        ]
        d["bounds"] = _collision_bounds(minimum, maximum)
    return d


def _parse_bhk_convex_vertices_shape(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {
        "material": _parse_collision_material_value(r),
        "radius": r.f32(),
    }
    r.take(24)  # vertices and normals properties
    vertex_count = r.u32()
    d["vertexCount"] = vertex_count
    bounds = _read_vec4_list_bounds(r, vertex_count, "collision vertex")
    if bounds is not None:
        d["bounds"] = bounds
    normal_count = _bounded_count(r, "collision normal", 5_000_000, 16)
    d["normalCount"] = normal_count
    r.take(normal_count * 16)
    return d


def _parse_bhk_compressed_mesh_shape(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {}
    target = r.ref()
    if target is not None:
        d["target"] = target
    d["userData"] = r.u32()
    d["radius"] = r.f32()
    d["unknownFloat"] = r.f32()
    d["scale"] = _vec4(r)
    d["radiusCopy"] = r.f32()
    d["scaleCopy"] = _vec4(r)
    data = r.ref()
    if data is not None:
        d["data"] = data
    return d


def _parse_bhk_compressed_mesh_shape_data(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {}
    d["bitsPerIndex"] = r.u32()
    d["bitsPerWIndex"] = r.u32()
    d["maskWIndex"] = r.u32()
    d["maskIndex"] = r.u32()
    d["error"] = r.f32()
    aabb_min = _vec4(r)
    aabb_max = _vec4(r)
    d["aabb"] = {"min": aabb_min, "max": aabb_max}
    d["bounds"] = _collision_bounds(aabb_min[:3], aabb_max[:3])
    d["weldingType"] = _enum_name(HK_WELDING_TYPE, r.u8())
    d["materialType"] = _enum_name(BHK_CMS_MAT_TYPE, r.u8())
    for bits in (32, 16, 8):
        count = _bounded_count(r, f"compressed mesh material{bits}", 1_000_000, 4)
        if count:
            r.take(count * 4)
            d[f"materials{bits}Count"] = count
    material_count = _bounded_count(
        r, "compressed mesh material", 65_536, 8
    )
    chunk_materials: list[dict] = []
    for _ in range(material_count):
        material = _parse_collision_material_value(r)
        chunk_materials.append({"material": material, "filter": _parse_havok_filter(r)})
    d["chunkMaterials"] = chunk_materials
    d["namedMaterialCount"] = r.u32()
    transform_count = _bounded_count(r, "compressed mesh transform", 1_000_000, 32)
    r.take(transform_count * 32)
    d["transformCount"] = transform_count
    big_vertex_count = _bounded_count(r, "compressed mesh big vertex", 5_000_000, 16)
    r.take(big_vertex_count * 16)
    d["bigVertexCount"] = big_vertex_count
    big_triangle_count = _bounded_count(r, "compressed mesh big triangle", 5_000_000, 12)
    r.take(big_triangle_count * 12)
    d["bigTriangleCount"] = big_triangle_count
    chunk_count = r.u32()
    if chunk_count > 1_000_000:
        raise NifError(f"compressed mesh chunk count {chunk_count} is unreasonable")
    d["chunkCount"] = chunk_count
    vertex_total = 0
    index_total = 0
    welding_total = 0
    for _ in range(chunk_count):
        r.take(16)  # chunk translation
        r.u32()  # material index
        r.u16()  # reference
        r.u16()  # transform index
        num_vertices = r.u32()
        if num_vertices % 3 != 0:
            raise NifError(
                f"compressed mesh chunk vertex count {num_vertices} is not a multiple of 3"
            )
        vertex_count = num_vertices // 3
        if vertex_count > 5_000_000:
            raise NifError(
                f"compressed mesh chunk vertex count {vertex_count} is unreasonable"
            )
        if vertex_count * 6 > r.remaining():
            raise NifError("compressed mesh chunk vertices exceed the block")
        r.take(vertex_count * 6)
        vertex_total += vertex_count
        index_count = _bounded_count(r, "compressed mesh chunk index", 50_000_000, 2)
        r.take(index_count * 2)
        index_total += index_count
        strip_count = _bounded_count(r, "compressed mesh chunk strip", 50_000_000, 2)
        r.take(strip_count * 2)
        welding_count = _bounded_count(
            r, "compressed mesh chunk welding", 50_000_000, 2
        )
        r.take(welding_count * 2)
        welding_total += welding_count
    d["vertexCount"] = vertex_total
    d["indexCount"] = index_total
    d["weldingCount"] = welding_total
    d["convexPieceCount"] = r.u32()
    return d


def _parse_bhk_mopp_bv_tree_shape(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {}
    shape = r.ref()
    if shape is not None:
        d["shape"] = shape
    r.take(12)
    d["scale"] = r.f32()
    data_size = r.u32()
    if data_size > 100_000_000:
        raise NifError(f"MOPP data size {data_size} is unreasonable")
    offset = _vec4(r)
    build_type = r.u8()
    if data_size > r.remaining():
        raise NifError(
            f"MOPP data size {data_size} exceeds the remaining {r.remaining()} bytes"
        )
    r.take(data_size)
    d["mopp"] = {
        "dataSize": data_size,
        "offset": offset,
        "buildType": _enum_name(HK_MOPP_CODE_BUILD_TYPE, build_type),
    }
    return d


def _parse_bhk_list_shape(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {}
    count = r.u32()
    if count > 4096:
        raise NifError(f"collision list shape count {count} is unreasonable")
    if count * 4 > r.remaining():
        raise NifError("collision list shape refs exceed the block")
    d["subShapes"] = [r.ref() for _ in range(count)]
    d["material"] = _parse_collision_material_value(r)
    r.take(24)  # child shape and child filter properties
    filter_count = _bounded_count(r, "collision list filter", 4096, 4)
    r.take(filter_count * 4)
    return d


def _parse_bhk_convex_list_shape(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {}
    count = r.u32()
    if count > 4096:
        raise NifError(f"convex list shape count {count} is unreasonable")
    if count * 4 > r.remaining():
        raise NifError("convex list shape refs exceed the block")
    d["subShapes"] = [r.ref() for _ in range(count)]
    d["material"] = _parse_collision_material_value(r)
    d["radius"] = r.f32()
    d["unknownInt"] = r.u32()
    d["unknownFloat"] = r.f32()
    r.take(12)
    d["useCachedAabb"] = r.bool_()
    d["closestPointMinDistance"] = r.f32()
    return d


def _parse_bhk_transform_shape(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {}
    shape = r.ref()
    if shape is not None:
        d["shape"] = shape
    d["material"] = _parse_collision_material_value(r)
    d["radius"] = r.f32()
    r.take(8)
    d["transform"] = [r.f32() for _ in range(16)]
    return d


def _parse_bhk_multi_sphere_shape(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {"material": _parse_collision_material_value(r)}
    r.take(12)
    count = _bounded_count(r, "multi sphere", 1024, 16)
    spheres: list[dict] = []
    minimum = [math.inf, math.inf, math.inf]
    maximum = [-math.inf, -math.inf, -math.inf]
    for _ in range(count):
        center = _vec3(r)
        radius = r.f32()
        spheres.append({"center": center, "radius": radius})
        radius_value = _collision_radius_value(radius)
        if radius_value is None:
            continue
        for axis in range(3):
            value = center[axis]
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            lower = float(value) - abs(radius_value)
            upper = float(value) + abs(radius_value)
            if lower < minimum[axis]:
                minimum[axis] = lower
            if upper > maximum[axis]:
                maximum[axis] = upper
    if spheres:
        d["spheres"] = spheres
    if math.isfinite(minimum[0]):
        d["bounds"] = _collision_bounds(minimum, maximum)
    return d


def _parse_bhk_plane_shape(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {"material": _parse_collision_material_value(r)}
    r.take(12)
    normal = _vec3(r)
    constant = r.f32()
    half_extents = _vec4(r)
    center = _vec4(r)
    d["planeNormal"] = normal
    d["planeConstant"] = constant
    d["aabbHalfExtents"] = half_extents
    d["aabbCenter"] = center
    halves = [abs(float(half_extents[i])) for i in range(3)]
    center_xyz = [float(center[i]) for i in range(3)]
    d["bounds"] = _collision_bounds(
        [center_xyz[i] - halves[i] for i in range(3)],
        [center_xyz[i] + halves[i] for i in range(3)],
    )
    return d


def _parse_bhk_packed_ni_tri_strips_shape(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {"userData": r.u32()}
    r.take(4)
    d["radius"] = r.f32()
    r.take(4)
    d["scale"] = _vec4(r)
    d["radiusCopy"] = r.f32()
    d["scaleCopy"] = _vec4(r)
    data = r.ref()
    if data is not None:
        d["data"] = data
    return d


def _parse_hk_packed_ni_tri_strips_data(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {}
    triangle_count = _bounded_count(r, "packed collision triangle", 5_000_000, 8)
    r.take(triangle_count * 8)
    d["triangleCount"] = triangle_count
    vertex_count = r.u32()
    if vertex_count > 5_000_000:
        raise NifError(f"packed collision vertex count {vertex_count} is unreasonable")
    compressed = r.bool_()
    d["vertexCount"] = vertex_count
    d["compressed"] = compressed
    vertex_size = 6 if compressed else 12
    if vertex_count * vertex_size > r.remaining():
        raise NifError("packed collision vertices exceed the block")
    raw = r.take(vertex_count * vertex_size)
    minimum = [math.inf, math.inf, math.inf]
    maximum = [-math.inf, -math.inf, -math.inf]
    if vertex_count:
        fmt = "<3e" if compressed else "<3f"
        for index in range(vertex_count):
            try:
                x, y, z = struct.unpack_from(fmt, raw, index * vertex_size)
            except (struct.error, OverflowError):
                continue
            if not all(math.isfinite(value) for value in (x, y, z)):
                continue
            for axis, value in enumerate((x, y, z)):
                if value < minimum[axis]:
                    minimum[axis] = value
                if value > maximum[axis]:
                    maximum[axis] = value
    if math.isfinite(minimum[0]):
        d["bounds"] = _collision_bounds(minimum, maximum)
    sub_count = r.u16()
    sub_shapes: list[dict] = []
    for _ in range(sub_count):
        filter_info = _parse_havok_filter(r)
        num_vertices = r.u32()
        material = _parse_collision_material_value(r)
        if len(sub_shapes) < 256:
            sub_shapes.append(
                {
                    "filter": filter_info,
                    "vertexCount": num_vertices,
                    "material": material,
                }
            )
    d["subShapeCount"] = sub_count
    if sub_shapes:
        d["subShapes"] = sub_shapes
    return d


def _parse_bhk_ni_tri_strips_shape(r: _Reader, strings: list[str]) -> dict:
    d: dict[str, Any] = {"material": _parse_collision_material_value(r)}
    d["radius"] = r.f32()
    r.take(20)
    d["growBy"] = r.u32()
    d["scale"] = _vec4(r)
    count = _bounded_count(r, "tri strips data ref", 4096, 4)
    d["stripsData"] = [r.ref() for _ in range(count)]
    filter_count = _bounded_count(r, "tri strips filter", 4096, 4)
    r.take(filter_count * 4)
    return d


COLLISION_PARSERS: dict[str, Any] = {
    "bhkCollisionObject": _parse_bhk_collision_object,
    "bhkBlendCollisionObject": _parse_bhk_blend_collision_object,
    "bhkPCollisionObject": _parse_bhk_collision_object,
    "bhkSPCollisionObject": _parse_bhk_collision_object,
    "bhkRigidBody": _parse_bhk_rigid_body,
    "bhkRigidBodyT": _parse_bhk_rigid_body,
    "bhkSimpleShapePhantom": _parse_bhk_simple_shape_phantom,
    "bhkAabbPhantom": _parse_bhk_aabb_phantom,
    "bhkBoxShape": _parse_bhk_box_shape,
    "bhkSphereShape": _parse_bhk_sphere_shape,
    "bhkCapsuleShape": _parse_bhk_capsule_shape,
    "bhkCylinderShape": _parse_bhk_cylinder_shape,
    "bhkConvexVerticesShape": _parse_bhk_convex_vertices_shape,
    "bhkCompressedMeshShape": _parse_bhk_compressed_mesh_shape,
    "bhkCompressedMeshShapeData": _parse_bhk_compressed_mesh_shape_data,
    "bhkMoppBvTreeShape": _parse_bhk_mopp_bv_tree_shape,
    "bhkListShape": _parse_bhk_list_shape,
    "bhkConvexListShape": _parse_bhk_convex_list_shape,
    "bhkTransformShape": _parse_bhk_transform_shape,
    "bhkConvexTransformShape": _parse_bhk_transform_shape,
    "bhkMultiSphereShape": _parse_bhk_multi_sphere_shape,
    "bhkPlaneShape": _parse_bhk_plane_shape,
    "bhkPackedNiTriStripsShape": _parse_bhk_packed_ni_tri_strips_shape,
    "hkPackedNiTriStripsData": _parse_hk_packed_ni_tri_strips_data,
    "bhkNiTriStripsShape": _parse_bhk_ni_tri_strips_shape,
}


PARSERS: dict[str, Any] = {
    "NiTextureTransformController": _parse_texture_transform_controller,
    "BSEffectShaderPropertyFloatController": _parse_effect_float_controller,
    "BSLightingShaderPropertyFloatController": _parse_lighting_float_controller,
    "BSLightingShaderPropertyUShortController": _parse_lighting_ushort_controller,
    "BSEffectShaderPropertyColorController": _parse_effect_color_controller,
    "BSLightingShaderPropertyColorController": _parse_lighting_color_controller,
    "NiFloatInterpolator": _parse_float_interpolator,
    "NiFloatData": _parse_float_data,
    "NiFloatExtraData": _parse_float_extra_data,
    "NiFloatExtraDataController": _parse_float_extra_data_controller,
    "NiUVController": _parse_uv_controller,
    "NiUVData": _parse_uv_data,
    "BSLightingShaderProperty": _parse_lighting_shader_property,
    "BSEffectShaderProperty": _parse_effect_shader_property,
    "BSWaterShaderProperty": _parse_water_shader_property,
    "BSSkyShaderProperty": _parse_sky_shader_property,
    "BSShaderTextureSet": _parse_shader_texture_set,
}

SHADER_PROPERTY_TYPES = frozenset(
    {
        "BSLightingShaderProperty",
        "BSEffectShaderProperty",
        "BSWaterShaderProperty",
        "BSSkyShaderProperty",
        "BSShaderTextureSet",
    }
)

_HEADER_PREFIXES = ("Gamebryo File Format", "NetImmerse File Format")


def _format_version(value: int) -> str:
    return f"{value >> 24}.{(value >> 16) & 0xFF}.{(value >> 8) & 0xFF}.{value & 0xFF}"


def _read_header_line(data: bytes) -> tuple[str, int]:
    newline = data.find(b"\n", 0, 256)
    if newline < 0:
        raise NifError("Not a NIF file: no header line.")
    line = data[:newline].decode("ascii", "replace").strip("\r")
    if not line.startswith(_HEADER_PREFIXES):
        raise NifError(f"Not a NIF file: unexpected header line {line[:40]!r}.")
    return line, newline + 1


def _generic_name(block_type: str, block: bytes, strings: list[str]) -> str | None:
    if block_type not in NI_OBJECT_NET_TYPES:
        return None
    try:
        r = _Reader(block)
        if block_type == "BSLightingShaderProperty":
            r.u32()
        index = r.ref()
    except NifError:
        return None
    name = _string_at(strings, index)
    return name or None


def parse_nif(
    data: bytes,
    geometry_fields: frozenset[str] | set[str] | None = None,
    include_bounds: bool = False,
    scene: bool = False,
) -> dict:
    """Parse a Skyrim SE NIF into a compact JSON-ready dictionary.

    Geometry blocks always record counts, vertex layout, flags, sphere, and
    material refs. Pass include_bounds=True to walk vertices and validate
    triangles, which adds computed bounds. Pass geometry_fields with any of
    positions, uvs, normals, tangents, colors, skin, and triangles to include
    raw per-vertex or index arrays for geometry blocks. The skin field also
    decodes raw NiSkinData and NiSkinPartition weights, bone indices, and
    triangle arrays. Skin instance, skin data, and skin partition blocks are
    decoded as metadata for both normal and scene parses. Pass scene=True to
    also decode node blocks and collision blocks for build_scene().
    """
    want = frozenset(geometry_fields or ())
    scan_data = bool(include_bounds or want)
    if len(data) < 32:
        raise NifError("Data is too small to be a NIF file.")
    header_line, pos = _read_header_line(data)
    r = _Reader(data, pos)
    version = r.u32()
    endian = r.u8()
    user_version = r.u32()
    if endian != 1:
        raise NifError(f"Unsupported endian marker {endian}; only little-endian NIF files work.")
    if version != NIF_VERSION_SSE:
        raise NifError(
            f"Unsupported NIF version {_format_version(version)}; only Skyrim 20.2.0.7 is decoded."
        )
    block_count = r.u32()
    if block_count > 1_000_000:
        raise NifError(f"Block count {block_count} is unreasonable.")

    bs_version = None
    if user_version >= 3:
        bs_version = r.u32()
        export_count = 4 if bs_version >= 103 else 3
        for index in range(export_count):
            size = r.u8()
            if size:
                r.take(size)
    if bs_version not in (83, 100):
        raise NifError(
            f"Unsupported Bethesda stream version {bs_version}; only Skyrim streams 83 and 100 are decoded."
        )

    type_count = r.u16()
    if type_count > 32768:
        raise NifError(f"Block type count {type_count} is unreasonable.")
    block_types: list[str] = [r.sized_string() for _ in range(type_count)]
    type_indices = [r.u16() & 0x7FFF for _ in range(block_count)]
    for index in type_indices:
        if index >= len(block_types):
            raise NifError(f"Block type index {index} is out of range.")
    block_sizes = [r.u32() for _ in range(block_count)]

    string_count = r.u32()
    if string_count > 1_000_000:
        raise NifError(f"String count {string_count} is unreasonable.")
    r.u32()  # max string length (not trusted)
    strings = [r.sized_string() for _ in range(string_count)]
    group_count = r.u32()
    if group_count > 100_000:
        raise NifError(f"Group count {group_count} is unreasonable.")
    groups = [r.u32() for _ in range(group_count)]

    total_block_bytes = sum(block_sizes)
    if r.pos + total_block_bytes > len(data):
        raise NifError(
            "Block sizes exceed the file length; the NIF header is corrupt."
        )

    parsed_blocks: list[dict] = []
    names: dict[str, str] = {}
    index_to_type = [block_types[index] for index in type_indices]
    for block_index in range(block_count):
        block_type = index_to_type[block_index]
        size = block_sizes[block_index]
        block_bytes = data[r.pos : r.pos + size]
        r.pos += size
        name = _generic_name(block_type, block_bytes, strings)
        if name:
            names[str(block_index)] = name
        parser = PARSERS.get(block_type)
        is_geometry = block_type in GEOMETRY_BLOCK_TYPES
        is_node = scene and block_type in NODE_BLOCK_TYPES
        is_skin = block_type in SKIN_BLOCK_TYPES
        collision_parser = COLLISION_PARSERS.get(block_type) if scene else None
        is_collision = collision_parser is not None
        if (
            parser is None
            and not is_geometry
            and not is_node
            and not is_skin
            and not is_collision
            and block_type != "NiTriShapeData"
        ):
            continue
        try:
            reader = _Reader(block_bytes)
            if is_node:
                fields = _parse_ni_node(reader, strings)
            elif block_type in SKIN_INSTANCE_BLOCK_TYPES:
                fields = _parse_ni_skin_instance(
                    reader, strings, block_type == "BSDismemberSkinInstance"
                )
            elif block_type == "NiSkinData":
                fields = _parse_ni_skin_data(reader, strings, "skin" in want)
            elif block_type == "NiSkinPartition":
                fields = _parse_ni_skin_partition(
                    reader, strings, "skin" in want, bs_version
                )
            elif block_type == "BSDynamicTriShape":
                fields = _parse_dynamic_tri_shape(reader, strings, want, scan_data)
            elif block_type == "BSSubIndexTriShape":
                fields = _parse_subindex_tri_shape(reader, strings, want, scan_data)
            elif block_type == "BSTriShape":
                fields = _parse_bstri_shape(reader, strings, want, scan_data)
            elif block_type == "NiTriShape":
                fields = _parse_ni_tri_shape(reader, strings, want, scan_data, False)
            elif block_type == "BSLODTriShape":
                fields = _parse_ni_tri_shape(reader, strings, want, scan_data, True)
            elif block_type == "NiTriShapeData":
                fields = _parse_ni_tri_shape_data(reader, strings, want, scan_data)
            elif is_collision:
                assert collision_parser is not None
                fields = collision_parser(reader, strings)
            else:
                assert parser is not None
                fields = parser(reader, strings)
            entry: dict[str, Any] = {
                "index": block_index,
                "type": block_type,
                "data": fields,
                "complete": reader.remaining() == 0,
            }
            if reader.remaining() != 0:
                entry["remainingBytes"] = reader.remaining()
            parsed_blocks.append(entry)
        except NifError as exc:
            parsed_blocks.append(
                {
                    "index": block_index,
                    "type": block_type,
                    "data": {},
                    "complete": False,
                    "error": str(exc),
                }
            )

    roots: list[int] = []
    footer_ok = False
    trailing = len(data) - r.pos
    try:
        if r.remaining() >= 4:
            root_count = r.u32()
            if root_count <= 4096 and r.remaining() >= root_count * 4:
                roots = [r.i32() for _ in range(root_count)]
                roots = [value for value in roots if value >= 0]
                footer_ok = r.remaining() == 0
                trailing = r.remaining()
    except NifError:
        footer_ok = False

    return {
        "format": {
            "version": _format_version(version),
            "userVersion": user_version,
            "stream": bs_version,
            "headerLine": header_line,
            "blockCount": block_count,
            "stringCount": len(strings),
            "groupCount": group_count,
            "groups": groups[:64],
            "roots": roots,
            "footerOk": footer_ok,
            "trailingBytes": trailing,
        },
        "blockTypes": index_to_type,
        "names": names,
        "parsed": parsed_blocks,
    }


# ---------------------------------------------------------------------------
# Enrichment and summaries
# ---------------------------------------------------------------------------

_CONTROLLER_HINT_KEYS = (
    "operation",
    "controlledVariable",
    "controlledColor",
    "textureSlot",
    "shaderMap",
    "extraDataName",
    "uvSet",
)


def _block_index(parsed: dict) -> dict[int, dict]:
    return {int(block["index"]): block for block in parsed.get("parsed", [])}


def _ref_info(parsed: dict, index: int | None) -> dict | None:
    if index is None:
        return None
    types = parsed.get("blockTypes", [])
    if index < 0 or index >= len(types):
        return None
    info: dict[str, Any] = {"index": index, "type": types[index]}
    name = parsed.get("names", {}).get(str(index))
    if name:
        info["name"] = name
    return info


def _resolve_float_animation(
    parsed: dict, by_index: dict[int, dict], interpolator_index: int | None
) -> dict | None:
    if interpolator_index is None:
        return None
    interp = by_index.get(interpolator_index)
    info: dict[str, Any] = {"interpolatorIndex": interpolator_index}
    if interp is None:
        types = parsed.get("blockTypes", [])
        if 0 <= interpolator_index < len(types):
            info["interpolatorType"] = types[interpolator_index]
        return info
    info["interpolatorType"] = interp["type"]
    data = interp.get("data", {})
    if interp["type"] == "NiFloatInterpolator":
        data_index = data.get("data")
        if data_index is None:
            info["poseValue"] = data.get("value")
        else:
            info["dataIndex"] = data_index
            data_block = by_index.get(data_index)
            if data_block is not None and data_block["type"] == "NiFloatData":
                keys = data_block.get("data", {})
                for key in ("numKeys", "interpolation", "keys"):
                    if key in keys:
                        info[key] = keys[key]
            else:
                info["poseValue"] = data.get("value")
    return info


def _shader_ref_info(
    parsed: dict, by_index: dict[int, dict], index: int | None
) -> dict | None:
    info = _ref_info(parsed, index)
    if info is None:
        return None
    block = by_index.get(index)
    if block is None or block["type"] not in SHADER_PROPERTY_TYPES:
        return info
    data = block.get("data", {})
    if "shaderFlags1" in data:
        active = data["shaderFlags1"].get("active", [])
        info["castShadows"] = "Cast_Shadows" in active
        info["receivesShadows"] = "Recieve_Shadows" in active
    for key in ("shaderType", "uvOffset", "uvScale", "alpha", "sourceTexture"):
        if key in data:
            info[key] = data[key]
    textures = data.get("textures")
    if textures is None and block["type"] == "BSLightingShaderProperty":
        tex_set_index = data.get("textureSet")
        if tex_set_index is not None:
            tex_block = by_index.get(tex_set_index)
            if tex_block is not None and tex_block["type"] == "BSShaderTextureSet":
                textures = tex_block.get("data", {}).get("textures")
    if textures is not None:
        info["textures"] = textures
    return info


def enrich_block(parsed: dict, block: dict, by_index: dict[int, dict] | None = None) -> dict:
    """Expand one parsed block for tool output: refs resolved, values inlined."""
    if by_index is None:
        by_index = _block_index(parsed)
    data = block.get("data", {})
    out: dict[str, Any] = {"index": block["index"], "type": block["type"]}
    if data.get("name"):
        out["name"] = data["name"]
    elif parsed.get("names", {}).get(str(block["index"])):
        out["name"] = parsed["names"][str(block["index"])]

    for key, value in data.items():
        if key in (
            "name",
            "target",
            "interpolator",
            "data",
            "textureSet",
            "shader",
            "skin",
            "skinData",
            "skinPartition",
            "skeletonRoot",
            "alphaProperty",
            "geometryData",
        ):
            continue
        if key in ("nextController",) and value is None:
            continue
        out[key] = value

    target = data.get("target")
    if target is not None:
        out["target"] = _ref_info(parsed, target)

    block_type = block["type"]
    if block_type.endswith("Controller"):
        anim = _resolve_float_animation(parsed, by_index, data.get("interpolator"))
        if anim is not None:
            out["animation"] = anim

    if block_type in SKIN_INSTANCE_BLOCK_TYPES:
        for key in ("skinData", "skinPartition", "skeletonRoot"):
            if data.get(key) is not None:
                out[key] = _ref_info(parsed, data.get(key))
        if "bones" in data:
            out["bones"] = [
                _ref_info(parsed, bone) or {"index": bone}
                for bone in data.get("bones", [])
            ]

    if block_type in GEOMETRY_BLOCK_TYPES:
        if data.get("shader") is not None:
            out["shader"] = _shader_ref_info(parsed, by_index, data.get("shader"))
        if data.get("skin") is not None:
            out["skin"] = _ref_info(parsed, data.get("skin"))
        if data.get("alphaProperty") is not None:
            out["alphaProperty"] = _ref_info(parsed, data.get("alphaProperty"))
        geometry_data_index = data.get("geometryData")
        if geometry_data_index is not None:
            out["geometryData"] = _ref_info(parsed, geometry_data_index)
            geometry_block = by_index.get(geometry_data_index)
            if geometry_block is not None and geometry_block["type"] == "NiTriShapeData":
                source = geometry_block.get("data", {})
                for key in (
                    "vertexCount",
                    "triangleCount",
                    "vertexAttributes",
                    "geometryDataFlags",
                    "bounds",
                    "boundingSphere",
                    "positions",
                    "uvs",
                    "normals",
                    "tangents",
                    "colors",
                    "triangles",
                ):
                    if key in source:
                        out[key] = source[key]

    if block_type == "BSLightingShaderProperty" and data.get("textureSet") is not None:
        tex_set_index = data["textureSet"]
        out["textureSet"] = tex_set_index
        tex_block = by_index.get(tex_set_index)
        if tex_block is not None and tex_block["type"] == "BSShaderTextureSet":
            out["textures"] = tex_block.get("data", {}).get("textures", [])

    if not block.get("complete"):
        out["incomplete"] = True
        if block.get("error"):
            out["parseError"] = block["error"]
        if block.get("remainingBytes"):
            out["remainingBytes"] = block["remainingBytes"]
    return out


def summarize(parsed: dict) -> dict:
    """Compact overview of a parsed NIF: format, type counts, controllers, shaders, geometry."""
    types = parsed.get("blockTypes", [])
    counts = Counter(types)
    by_index = _block_index(parsed)
    controllers: list[dict] = []
    shaders: list[dict] = []
    geometry: list[dict] = []
    for block in parsed.get("parsed", []):
        block_type = block["type"]
        if block_type.endswith("Controller"):
            view = enrich_block(parsed, block, by_index)
            item: dict[str, Any] = {"index": view["index"], "type": block_type}
            if view.get("name"):
                item["name"] = view["name"]
            if view.get("target"):
                item["target"] = view["target"]
            for key in _CONTROLLER_HINT_KEYS:
                if key in view:
                    item[key] = view[key]
            anim = view.get("animation")
            if anim:
                hint: dict[str, Any] = {"interpolatorType": anim.get("interpolatorType")}
                if "numKeys" in anim:
                    hint["numKeys"] = anim["numKeys"]
                if "interpolation" in anim:
                    hint["interpolation"] = anim["interpolation"]
                if "keys" in anim:
                    keys = anim["keys"]
                    if keys:
                        hint["keyValues"] = [k.get("value") for k in keys[:8]]
                        if len(keys) > 8:
                            hint["keysTruncated"] = True
                elif "poseValue" in anim:
                    hint["poseValue"] = anim["poseValue"]
                item["animation"] = hint
            controllers.append(item)
        elif block_type in SHADER_PROPERTY_TYPES:
            view = enrich_block(parsed, block, by_index)
            item = {"index": view["index"], "type": block_type}
            if view.get("name"):
                item["name"] = view["name"]
            for key in ("shaderType", "uvOffset", "uvScale", "sourceTexture", "textures"):
                if key in view:
                    item[key] = view[key]
            if "textures" not in item and block_type == "BSShaderTextureSet":
                item["textures"] = view.get("textures", [])
            if "waterShaderFlags" in view:
                item["waterShaderFlags"] = view["waterShaderFlags"]
            if view.get("incomplete"):
                item["incomplete"] = True
            shaders.append(item)
        elif block_type in GEOMETRY_BLOCK_TYPES:
            view = enrich_block(parsed, block, by_index)
            item = {"index": view["index"], "type": block_type}
            if view.get("name"):
                item["name"] = view["name"]
            for key in (
                "vertexCount",
                "triangleCount",
                "dynamicVertexCount",
                "dataSize",
                "bounds",
            ):
                if key in view:
                    item[key] = view[key]
            shader_view = view.get("shader")
            if isinstance(shader_view, dict):
                shader_item: dict[str, Any] = {
                    "index": shader_view.get("index"),
                    "type": shader_view.get("type"),
                }
                if "castShadows" in shader_view:
                    shader_item["castShadows"] = shader_view["castShadows"]
                textures = shader_view.get("textures") or []
                first_texture = next((texture for texture in textures if texture), None)
                if first_texture is None:
                    first_texture = shader_view.get("sourceTexture")
                if first_texture:
                    shader_item["texture"] = first_texture
                item["shader"] = shader_item
            elif shader_view is not None:
                item["shader"] = shader_view
            if view.get("incomplete"):
                item["incomplete"] = True
            geometry.append(item)
    incomplete = sum(1 for block in parsed.get("parsed", []) if not block.get("complete"))
    fmt = parsed.get("format", {})
    small_format = {
        key: fmt[key]
        for key in (
            "version",
            "userVersion",
            "stream",
            "blockCount",
            "stringCount",
            "groupCount",
            "roots",
            "footerOk",
            "trailingBytes",
        )
        if key in fmt
    }
    geometry_total = len(geometry)
    out: dict[str, Any] = {
        "format": small_format,
        "blockCounts": dict(counts.most_common()),
        "decodedBlockCount": len(parsed.get("parsed", [])),
        "incompleteBlocks": incomplete,
        "controllers": controllers,
        "shaders": shaders,
        "geometry": geometry[:64],
    }
    if geometry_total > 64:
        out["geometryTruncated"] = True
        out["geometryTotal"] = geometry_total
    return out


# ---------------------------------------------------------------------------
# Scene graph and world bounds
# ---------------------------------------------------------------------------

_IDENTITY_ROTATION = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]


def _scene_number(value: float) -> float:
    result = round(float(value), 6)
    return 0.0 if result == 0.0 else result


def _scene_vector(values: Any, length: int, default: list[float]) -> list[float]:
    if not isinstance(values, (list, tuple)) or len(values) != length:
        return list(default)
    out: list[float] = []
    for value, fallback in zip(values, default):
        try:
            out.append(float(value))
        except (TypeError, ValueError):
            out.append(fallback)
    return out


def _local_transform(data: dict) -> dict[str, Any]:
    scale = data.get("scale", 1.0)
    try:
        scale_value = float(scale)
    except (TypeError, ValueError):
        scale_value = 1.0
    return {
        "translation": _scene_vector(data.get("translation"), 3, [0.0, 0.0, 0.0]),
        "rotation": _scene_vector(data.get("rotation"), 9, _IDENTITY_ROTATION),
        "scale": scale_value,
    }


def _identity_transform() -> dict[str, Any]:
    return {
        "translation": [0.0, 0.0, 0.0],
        "rotation": list(_IDENTITY_ROTATION),
        "scale": 1.0,
    }


def _rotation_multiply(a: list[float], b: list[float]) -> list[float]:
    """Multiply two 3x3 matrices stored in NIF column-major order."""
    out = [0.0] * 9
    for col in range(3):
        for row in range(3):
            out[col * 3 + row] = sum(
                a[k * 3 + row] * b[col * 3 + k] for k in range(3)
            )
    return out


def _rotation_apply(rotation: list[float], vector: list[float]) -> list[float]:
    """Apply a NIF column-major 3x3 rotation matrix to a 3D vector."""
    x, y, z = vector
    return [
        rotation[0] * x + rotation[3] * y + rotation[6] * z,
        rotation[1] * x + rotation[4] * y + rotation[7] * z,
        rotation[2] * x + rotation[5] * y + rotation[8] * z,
    ]


def _compose_transforms(parent: dict[str, Any], local: dict[str, Any]) -> dict[str, Any]:
    """Compose parent and local NIF transforms with uniform scaling."""
    rotation = _rotation_multiply(parent["rotation"], local["rotation"])
    scale = parent["scale"] * local["scale"]
    scaled_local = [component * parent["scale"] for component in local["translation"]]
    rotated = _rotation_apply(parent["rotation"], scaled_local)
    translation = [
        rotated[index] + parent["translation"][index] for index in range(3)
    ]
    return {"translation": translation, "rotation": rotation, "scale": scale}


def _transform_output(transform: dict[str, Any]) -> dict[str, Any]:
    return {
        "translation": [_scene_number(value) for value in transform["translation"]],
        "rotation": [_scene_number(value) for value in transform["rotation"]],
        "scale": _scene_number(transform["scale"]),
    }


def _transform_point(transform: dict[str, Any], point: list[float]) -> list[float]:
    scaled = [component * transform["scale"] for component in point]
    rotated = _rotation_apply(transform["rotation"], scaled)
    return [rotated[index] + transform["translation"][index] for index in range(3)]


def _world_bounds(bounds: dict[str, Any], transform: dict[str, Any]) -> dict[str, Any] | None:
    minimum = bounds.get("min")
    maximum = bounds.get("max")
    if (
        not isinstance(minimum, (list, tuple))
        or not isinstance(maximum, (list, tuple))
        or len(minimum) != 3
        or len(maximum) != 3
    ):
        return None
    try:
        mins = [float(value) for value in minimum]
        maxs = [float(value) for value in maximum]
    except (TypeError, ValueError):
        return None
    world_min = [math.inf, math.inf, math.inf]
    world_max = [-math.inf, -math.inf, -math.inf]
    for x in (mins[0], maxs[0]):
        for y in (mins[1], maxs[1]):
            for z in (mins[2], maxs[2]):
                point = _transform_point(transform, [x, y, z])
                for axis in range(3):
                    if point[axis] < world_min[axis]:
                        world_min[axis] = point[axis]
                    if point[axis] > world_max[axis]:
                        world_max[axis] = point[axis]
    return {
        "min": [_scene_number(value) for value in world_min],
        "max": [_scene_number(value) for value in world_max],
        "size": [
            _scene_number(world_max[axis] - world_min[axis]) for axis in range(3)
        ],
    }


def _shape_local_bounds(
    parsed: dict, by_index: dict[int, dict], block: dict
) -> dict[str, Any] | None:
    data = block.get("data", {})
    bounds = data.get("bounds")
    if isinstance(bounds, dict):
        return bounds
    geometry_data = data.get("geometryData")
    if geometry_data is not None:
        data_block = by_index.get(int(geometry_data))
        if data_block is not None:
            bounds = data_block.get("data", {}).get("bounds")
            if isinstance(bounds, dict):
                return bounds
    return None


def _scene_shader(
    parsed: dict, by_index: dict[int, dict], index: int
) -> dict[str, Any]:
    info = _shader_ref_info(parsed, by_index, index) or {"index": index}
    block = by_index.get(index)
    if block is not None and block["type"] in SHADER_PROPERTY_TYPES:
        data = block.get("data", {})
        for key in ("shaderFlags1", "shaderFlags2"):
            if isinstance(data.get(key), dict):
                info[key] = data[key]
        flags1 = data.get("shaderFlags1")
        if isinstance(flags1, dict):
            active = flags1.get("active", [])
            info.setdefault("castShadows", "Cast_Shadows" in active)
            info.setdefault("receivesShadows", "Recieve_Shadows" in active)
    return info


DEFAULT_MAX_SKIN_BONES = 128
DEFAULT_MAX_SKIN_PARTITIONS = 64


def _cap_value(value: Any, default: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(1, min(number, maximum))


def _skin_bone_entry(parsed: dict, slot: int, block_index: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"index": slot, "block": block_index}
    if isinstance(block_index, int) and block_index >= 0:
        name = parsed.get("names", {}).get(str(block_index))
        if name:
            entry["name"] = name
    return entry


def resolve_skin_info(
    parsed: dict,
    shape_data: dict[str, Any],
    *,
    max_bones: int = DEFAULT_MAX_SKIN_BONES,
    max_partitions: int = DEFAULT_MAX_SKIN_PARTITIONS,
    max_vertices: int | None = None,
    max_triangles: int | None = None,
    include_partition_data: bool = False,
    by_index: dict[int, dict] | None = None,
) -> dict[str, Any]:
    """Resolve a shape's skin instance, bone names, and partition data.

    Returns a dictionary with hasSkin=True for a decoded skinned shape. The
    bones list pairs each bone slot index with its NIF node block index and
    node name. Skin partition arrays are included only when parsed with
    geometry_fields containing skin and include_partition_data is True. Bone,
    partition, vertex, and triangle lists are capped, and truncation flags are
    set when data is omitted.
    """
    if by_index is None:
        by_index = _block_index(parsed)
    if shape_data.get("skin") is None:
        return {"hasSkin": False}
    try:
        instance_index = int(shape_data["skin"])
    except (TypeError, ValueError):
        return {"hasSkin": False}
    instance_block = by_index.get(instance_index)
    if (
        instance_block is None
        or instance_block.get("error")
        or instance_block.get("type") not in SKIN_INSTANCE_BLOCK_TYPES
    ):
        return {
            "hasSkin": False,
            "index": instance_index,
            "reason": "skin instance block is missing or not decoded",
        }
    instance_data = instance_block.get("data", {})
    bone_cap = _cap_value(max_bones, DEFAULT_MAX_SKIN_BONES, 4096)
    partition_cap = _cap_value(
        max_partitions, DEFAULT_MAX_SKIN_PARTITIONS, 1024
    )
    info: dict[str, Any] = {
        "hasSkin": True,
        "index": instance_index,
        "type": instance_block["type"],
    }
    truncated = False
    bones_truncated = False
    if instance_data.get("skeletonRoot") is not None:
        info["skeletonRoot"] = _ref_info(parsed, instance_data["skeletonRoot"])

    raw_bones = instance_data.get("bones")
    bone_refs = raw_bones if isinstance(raw_bones, list) else []
    info["boneCount"] = len(bone_refs)
    bones = [
        _skin_bone_entry(parsed, slot, block_index)
        for slot, block_index in enumerate(bone_refs[:bone_cap])
    ]
    info["bones"] = bones
    if len(bone_refs) > bone_cap:
        bones_truncated = True
        truncated = True

    dismember = instance_data.get("partitions")
    if isinstance(dismember, list):
        info["dismemberPartitions"] = dismember[:partition_cap]
        if len(dismember) > partition_cap:
            info["dismemberPartitionsTruncated"] = True
            truncated = True

    data_index = instance_data.get("skinData")
    if data_index is not None:
        data_info = _ref_info(parsed, data_index) or {"index": data_index}
        data_block = by_index.get(data_index) if isinstance(data_index, int) else None
        if (
            data_block is not None
            and not data_block.get("error")
            and data_block.get("type") == "NiSkinData"
        ):
            data_body = data_block.get("data", {})
            for key in ("boneCount", "hasVertexWeights", "skinTransform"):
                if key in data_body:
                    data_info[key] = data_body[key]
        info["skinData"] = data_info

    partition_index = instance_data.get("skinPartition")
    if partition_index is not None:
        partition_info = _ref_info(parsed, partition_index) or {
            "index": partition_index
        }
        partition_block = (
            by_index.get(partition_index) if isinstance(partition_index, int) else None
        )
        partition_body: dict[str, Any] = {}
        if (
            partition_block is not None
            and not partition_block.get("error")
            and partition_block.get("type") == "NiSkinPartition"
        ):
            partition_body = partition_block.get("data", {})
        raw_partitions = partition_body.get("partitions")
        if not isinstance(raw_partitions, list):
            raw_partitions = []
        partition_count = partition_body.get("partitionCount", len(raw_partitions))
        partition_info["partitionCount"] = partition_count
        for key in (
            "dataSize",
            "vertexSize",
            "vertexCount",
            "vertexDesc",
            "vertexAttributes",
        ):
            if key in partition_body:
                partition_info[key] = partition_body[key]
        info["skinPartition"] = partition_info
        info["partitionCount"] = partition_count
        partitions_out: list[dict[str, Any]] = []
        for part_index, source in enumerate(raw_partitions[:partition_cap]):
            if not isinstance(source, dict):
                continue
            entry: dict[str, Any] = {
                "index": part_index,
                "vertexCount": source.get("vertexCount", 0),
                "triangleCount": source.get("triangleCount", 0),
                "boneCount": source.get("boneCount", 0),
                "weightsPerVertex": source.get("weightsPerVertex", 0),
            }
            if source.get("stripCount"):
                entry["stripCount"] = source["stripCount"]
            if source.get("lodLevel"):
                entry["lodLevel"] = source["lodLevel"]
            if source.get("globalVB"):
                entry["globalVB"] = True
            part_bones = source.get("bones")
            if isinstance(part_bones, list):
                entry["bones"] = part_bones[:bone_cap]
                if len(part_bones) > bone_cap:
                    entry["bonesTruncated"] = True
                    bones_truncated = True
                    truncated = True
            if include_partition_data:
                for key in ("vertexMap", "vertexWeights", "boneIndices"):
                    value = source.get(key)
                    if isinstance(value, list):
                        if max_vertices is not None and len(value) > int(max_vertices):
                            entry[key] = value[: int(max_vertices)]
                            entry["verticesTruncated"] = True
                            truncated = True
                        else:
                            entry[key] = value
                triangles = source.get("triangles")
                if isinstance(triangles, list):
                    if max_triangles is not None and len(triangles) > int(max_triangles):
                        entry["triangles"] = triangles[: int(max_triangles)]
                        entry["trianglesTruncated"] = True
                        truncated = True
                    else:
                        entry["triangles"] = triangles
                if "strips" in source:
                    entry["strips"] = source["strips"]
            partitions_out.append(entry)
        if partitions_out:
            info["partitions"] = partitions_out
        if len(raw_partitions) > partition_cap:
            info["partitionsTruncated"] = True
            truncated = True
    if bones_truncated:
        info["bonesTruncated"] = True
    if truncated:
        info["truncated"] = True
    return info


def _bounds_union(bounds_list: list[dict | None]) -> dict | None:
    valid = [
        bounds
        for bounds in bounds_list
        if isinstance(bounds, dict)
        and isinstance(bounds.get("min"), (list, tuple))
        and isinstance(bounds.get("max"), (list, tuple))
        and len(bounds["min"]) == 3
        and len(bounds["max"]) == 3
    ]
    if not valid:
        return None
    minimum = [math.inf, math.inf, math.inf]
    maximum = [-math.inf, -math.inf, -math.inf]
    for bounds in valid:
        for axis in range(3):
            minimum[axis] = min(minimum[axis], float(bounds["min"][axis]))
            maximum[axis] = max(maximum[axis], float(bounds["max"][axis]))
    return _collision_bounds(minimum, maximum)


def _transform_bounds_matrix(
    bounds: dict, matrix: Any
) -> dict | None:
    if (
        not isinstance(matrix, (list, tuple))
        or len(matrix) != 16
        or not all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            for value in matrix
        )
    ):
        return None
    minimum = bounds.get("min")
    maximum = bounds.get("max")
    if (
        not isinstance(minimum, (list, tuple))
        or not isinstance(maximum, (list, tuple))
        or len(minimum) != 3
        or len(maximum) != 3
    ):
        return None

    def transform(point: list[float]) -> list[float]:
        x, y, z = point
        return [
            x * matrix[0] + y * matrix[1] + z * matrix[2] + matrix[3],
            x * matrix[4] + y * matrix[5] + z * matrix[6] + matrix[7],
            x * matrix[8] + y * matrix[9] + z * matrix[10] + matrix[11],
        ]

    world_min = [math.inf, math.inf, math.inf]
    world_max = [-math.inf, -math.inf, -math.inf]
    for x in (float(minimum[0]), float(maximum[0])):
        for y in (float(minimum[1]), float(maximum[1])):
            for z in (float(minimum[2]), float(maximum[2])):
                point = transform([x, y, z])
                for axis in range(3):
                    world_min[axis] = min(world_min[axis], point[axis])
                    world_max[axis] = max(world_max[axis], point[axis])
    return _collision_bounds(world_min, world_max)


def _build_collision_summary(
    parsed: dict,
    by_index: dict[int, dict],
    nodes_out: list[dict],
    shapes_out: list[dict],
) -> dict[str, Any]:
    types = parsed.get("blockTypes", [])

    def block_type_at(index: int | None) -> str | None:
        if index is None:
            return None
        try:
            value = int(index)
        except (TypeError, ValueError):
            return None
        if 0 <= value < len(types):
            return types[value]
        return None

    def ref_info(index: int | None) -> dict | None:
        if index is None:
            return None
        info = _ref_info(parsed, int(index))
        if info is None:
            return {"index": int(index), "missing": True}
        return info

    collision_objects: list[dict] = []
    collision_bodies: list[dict] = []
    collision_shapes: list[dict] = []
    unsupported: list[dict] = []
    unsupported_seen: set[int] = set()
    represented: set[int] = set()

    def add_unsupported(
        index: int | None,
        block_type: str | None,
        role: str,
        reason: str,
        extra: dict | None = None,
    ) -> None:
        if index is None:
            return
        index = int(index)
        if index in unsupported_seen:
            return
        unsupported_seen.add(index)
        entry: dict[str, Any] = {
            "index": index,
            "type": block_type,
            "role": role,
            "supported": False,
            "reason": reason,
        }
        if extra:
            for key, value in extra.items():
                if value is not None:
                    entry[key] = value
        unsupported.append(entry)

    owners: list[tuple[int, dict]] = []
    for entry in list(nodes_out) + list(shapes_out):
        block = by_index.get(entry["index"])
        if block is None:
            continue
        collision_ref = block.get("data", {}).get("collision")
        if collision_ref is None:
            continue
        owner: dict[str, Any] = {"index": entry["index"], "type": entry["type"]}
        if entry.get("name"):
            owner["name"] = entry["name"]
        owners.append((int(collision_ref), owner))

    built_shapes: dict[int, dict] = {}
    shape_stack: set[int] = set()
    missing_shape_links: set[int | None] = set()

    def process_shape(index: int | None, referenced_by: int) -> dict:
        if index is None:
            if None not in missing_shape_links:
                missing_shape_links.add(None)
                collision_shapes.append(
                    {
                        "index": None,
                        "type": None,
                        "missing": True,
                        "referencedBy": referenced_by,
                        "reason": "collision body has no shape link",
                    }
                )
            return {"missing": True}
        index = int(index)
        if index in built_shapes:
            return ref_info(index) or {"index": index}
        if index in shape_stack:
            return ref_info(index) or {"index": index}
        stype = block_type_at(index)
        if stype is None:
            if index not in missing_shape_links:
                missing_shape_links.add(index)
                collision_shapes.append(
                    {
                        "index": index,
                        "type": None,
                        "missing": True,
                        "referencedBy": referenced_by,
                        "reason": f"collision shape block index {index} does not exist",
                    }
                )
            return {"index": index, "missing": True}
        if stype not in COLLISION_SHAPE_TYPES:
            add_unsupported(
                index,
                stype,
                "shape",
                "unsupported collision shape type",
                {"referencedBy": referenced_by},
            )
            return {"index": index, "type": stype, "supported": False}
        block = by_index.get(index)
        if block is None or block.get("error"):
            add_unsupported(
                index,
                stype,
                "shape",
                "collision shape block could not be decoded",
                {
                    "referencedBy": referenced_by,
                    "error": block.get("error") if block else None,
                },
            )
            return {"index": index, "type": stype, "supported": False}

        represented.add(index)
        shape_stack.add(index)
        data = block.get("data", {})
        entry: dict[str, Any] = {"index": index, "type": stype}
        material = data.get("material")
        if isinstance(material, dict):
            entry["material"] = material
        if "radius" in data:
            entry["radius"] = data["radius"]
        if stype == "bhkBoxShape":
            if "dimensions" in data:
                entry["dimensions"] = data["dimensions"]
        elif stype == "bhkCapsuleShape":
            for key in ("firstPoint", "firstRadius", "secondPoint", "secondRadius"):
                if key in data:
                    entry[key] = data[key]
        elif stype == "bhkCylinderShape":
            for key in ("vertexA", "vertexB", "cylinderRadius"):
                if key in data:
                    entry[key] = data[key]
        elif stype == "bhkConvexVerticesShape":
            entry["vertexCount"] = data.get("vertexCount", 0)
            entry["normalCount"] = data.get("normalCount", 0)
        elif stype == "bhkCompressedMeshShape":
            if data.get("target") is not None:
                entry["target"] = ref_info(data["target"])
            for key in ("userData", "scale", "radiusCopy", "scaleCopy"):
                if key in data:
                    entry[key] = data[key]
            data_index = data.get("data")
            if data_index is not None:
                data_index = int(data_index)
                entry["data"] = ref_info(data_index)
                data_block = by_index.get(data_index)
                data_type = block_type_at(data_index)
                if (
                    data_block is None
                    or data_type != "bhkCompressedMeshShapeData"
                ):
                    add_unsupported(
                        data_index,
                        data_type,
                        "shapeData",
                        "collision mesh data block is missing or unsupported",
                        {"referencedBy": index},
                    )
                elif data_block.get("error"):
                    add_unsupported(
                        data_index,
                        data_type,
                        "shapeData",
                        "collision mesh data block could not be decoded",
                        {
                            "referencedBy": index,
                            "error": data_block.get("error"),
                        },
                    )
                else:
                    represented.add(data_index)
                    mesh = data_block.get("data", {})
                    if isinstance(mesh.get("bounds"), dict):
                        entry["bounds"] = mesh["bounds"]
                    materials = [
                        item["material"]
                        for item in mesh.get("chunkMaterials", [])
                        if isinstance(item, dict)
                        and isinstance(item.get("material"), dict)
                    ]
                    if materials:
                        entry["materials"] = materials
                        entry.setdefault("material", materials[0])
                    mesh_summary: dict[str, Any] = {}
                    if materials:
                        mesh_summary["chunkMaterialCount"] = len(materials)
                    for key in (
                        "transformCount",
                        "bigVertexCount",
                        "bigTriangleCount",
                        "chunkCount",
                        "vertexCount",
                        "indexCount",
                        "weldingCount",
                        "convexPieceCount",
                        "weldingType",
                        "materialType",
                    ):
                        if key in mesh:
                            mesh_summary[key] = mesh[key]
                    if mesh_summary:
                        entry["mesh"] = mesh_summary
        elif stype == "bhkMoppBvTreeShape":
            for key in ("scale", "mopp"):
                if key in data:
                    entry[key] = data[key]
            child = data.get("shape")
            entry["shape"] = ref_info(child)
            if child is not None:
                child_ref = process_shape(child, index)
                entry["shape"] = child_ref
                child_entry = built_shapes.get(int(child))
                if child_entry and isinstance(child_entry.get("bounds"), dict):
                    entry["bounds"] = child_entry["bounds"]
        elif stype in ("bhkListShape", "bhkConvexListShape"):
            sub_refs: list[dict] = []
            child_bounds: list[dict | None] = []
            for sub in data.get("subShapes", []):
                sub_ref = process_shape(sub, index)
                sub_refs.append(sub_ref)
                if isinstance(sub, int):
                    child_entry = built_shapes.get(sub)
                    if child_entry is not None:
                        child_bounds.append(child_entry.get("bounds"))
            entry["subShapes"] = sub_refs
            if stype == "bhkConvexListShape":
                for key in ("useCachedAabb", "closestPointMinDistance"):
                    if key in data:
                        entry[key] = data[key]
            bounds = _bounds_union(child_bounds)
            if bounds is not None:
                entry["bounds"] = bounds
        elif stype in ("bhkTransformShape", "bhkConvexTransformShape"):
            child = data.get("shape")
            entry["shape"] = ref_info(child)
            if "transform" in data:
                entry["transform"] = data["transform"]
            if child is not None:
                child_ref = process_shape(child, index)
                entry["shape"] = child_ref
                child_entry = built_shapes.get(int(child))
                if child_entry and isinstance(child_entry.get("bounds"), dict):
                    transformed = _transform_bounds_matrix(
                        child_entry["bounds"], data.get("transform")
                    )
                    if transformed is not None:
                        entry["bounds"] = transformed
        elif stype == "bhkMultiSphereShape":
            if "spheres" in data:
                entry["spheres"] = data["spheres"]
        elif stype == "bhkPlaneShape":
            for key in (
                "planeNormal",
                "planeConstant",
                "aabbHalfExtents",
                "aabbCenter",
            ):
                if key in data:
                    entry[key] = data[key]
        elif stype == "bhkPackedNiTriStripsShape":
            for key in ("userData", "scale", "radiusCopy", "scaleCopy"):
                if key in data:
                    entry[key] = data[key]
            data_index = data.get("data")
            if data_index is not None:
                data_index = int(data_index)
                entry["data"] = ref_info(data_index)
                data_block = by_index.get(data_index)
                data_type = block_type_at(data_index)
                if data_block is None or data_type != "hkPackedNiTriStripsData":
                    add_unsupported(
                        data_index,
                        data_type,
                        "shapeData",
                        "packed collision data block is missing or unsupported",
                        {"referencedBy": index},
                    )
                elif data_block.get("error"):
                    add_unsupported(
                        data_index,
                        data_type,
                        "shapeData",
                        "packed collision data block could not be decoded",
                        {
                            "referencedBy": index,
                            "error": data_block.get("error"),
                        },
                    )
                else:
                    represented.add(data_index)
                    mesh = data_block.get("data", {})
                    if isinstance(mesh.get("bounds"), dict):
                        entry["bounds"] = mesh["bounds"]
                    for key in ("triangleCount", "vertexCount", "compressed"):
                        if key in mesh:
                            entry[key] = mesh[key]
                    materials = [
                        sub["material"]
                        for sub in mesh.get("subShapes", [])
                        if isinstance(sub, dict)
                        and isinstance(sub.get("material"), dict)
                    ]
                    if materials:
                        entry["materials"] = materials
                        entry.setdefault("material", materials[0])
        elif stype == "bhkNiTriStripsShape":
            for key in ("growBy", "scale"):
                if key in data:
                    entry[key] = data[key]
            entry["stripsData"] = [
                ref_info(item) for item in data.get("stripsData", [])
            ]
        if "bounds" not in entry and isinstance(data.get("bounds"), dict):
            entry["bounds"] = data["bounds"]

        built_shapes[index] = entry
        collision_shapes.append(entry)
        shape_stack.discard(index)
        return ref_info(index) or {"index": index}

    for collision_index, owner in owners:
        ctype = block_type_at(collision_index)
        if ctype is None:
            collision_objects.append(
                {
                    "index": collision_index,
                    "type": None,
                    "owner": owner,
                    "missing": True,
                    "reason": f"collision block index {collision_index} does not exist",
                }
            )
            continue
        if ctype not in COLLISION_OBJECT_TYPES:
            add_unsupported(
                collision_index,
                ctype,
                "collisionObject",
                "unsupported collision object type",
                {"owner": owner},
            )
            continue
        object_block = by_index.get(collision_index)
        if object_block is None or object_block.get("error"):
            reason = "collision object block could not be decoded"
            add_unsupported(
                collision_index,
                ctype,
                "collisionObject",
                reason,
                {
                    "owner": owner,
                    "error": object_block.get("error") if object_block else None,
                },
            )
            collision_objects.append(
                {
                    "index": collision_index,
                    "type": ctype,
                    "owner": owner,
                    "missing": True,
                    "reason": reason,
                }
            )
            continue
        represented.add(collision_index)
        object_data = object_block.get("data", {})
        object_entry: dict[str, Any] = {
            "index": collision_index,
            "type": ctype,
            "owner": owner,
        }
        if object_data.get("target") is not None:
            object_entry["target"] = ref_info(object_data["target"])
        if "flags" in object_data:
            object_entry["flags"] = object_data["flags"]
        if ctype == "bhkBlendCollisionObject":
            for key in ("heirGain", "velGain"):
                if key in object_data:
                    object_entry[key] = object_data[key]
        body_ref = object_data.get("body")
        object_entry["body"] = ref_info(body_ref)
        collision_objects.append(object_entry)

        if body_ref is None:
            collision_bodies.append(
                {
                    "index": None,
                    "type": None,
                    "collisionObject": {
                        "index": collision_index,
                        "type": ctype,
                    },
                    "owner": owner,
                    "missing": True,
                    "reason": "collision object has no body link",
                }
            )
            continue
        body_ref = int(body_ref)
        btype = block_type_at(body_ref)
        if btype is None:
            collision_bodies.append(
                {
                    "index": body_ref,
                    "type": None,
                    "collisionObject": {
                        "index": collision_index,
                        "type": ctype,
                    },
                    "owner": owner,
                    "missing": True,
                    "reason": f"collision body block index {body_ref} does not exist",
                }
            )
            continue
        if btype not in COLLISION_BODY_TYPES:
            add_unsupported(
                body_ref,
                btype,
                "body",
                "unsupported collision body type",
                {"owner": owner, "collisionObject": collision_index},
            )
            continue
        body_block = by_index.get(body_ref)
        if body_block is None or body_block.get("error"):
            reason = "collision body block could not be decoded"
            add_unsupported(
                body_ref,
                btype,
                "body",
                reason,
                {
                    "owner": owner,
                    "collisionObject": collision_index,
                    "error": body_block.get("error") if body_block else None,
                },
            )
            collision_bodies.append(
                {
                    "index": body_ref,
                    "type": btype,
                    "collisionObject": {
                        "index": collision_index,
                        "type": ctype,
                    },
                    "owner": owner,
                    "missing": True,
                    "reason": reason,
                }
            )
            continue
        represented.add(body_ref)
        body_data = body_block.get("data", {})
        body_entry: dict[str, Any] = {
            "index": body_ref,
            "type": btype,
            "collisionObject": {"index": collision_index, "type": ctype},
            "owner": owner,
        }
        shape_ref = body_data.get("shape")
        body_entry["shape"] = ref_info(shape_ref)
        for key in (
            "filter",
            "broadPhase",
            "collisionResponse",
            "processContactCallbackDelay",
            "motionType",
            "mass",
            "friction",
            "restitution",
            "translation",
            "rotation",
            "linearVelocity",
            "angularVelocity",
            "center",
            "gravityFactor",
            "linearDamping",
            "angularDamping",
            "timeFactor",
            "penetrationDepth",
            "deactivatorType",
            "solverDeactivation",
            "qualityType",
            "bodyFlags",
        ):
            if key in body_data:
                body_entry[key] = body_data[key]
        if isinstance(body_data.get("bounds"), dict):
            body_entry["bounds"] = body_data["bounds"]
        constraints = body_data.get("constraints") or []
        if constraints:
            body_entry["constraints"] = [ref_info(item) for item in constraints]
            for constraint in constraints:
                if constraint is None:
                    continue
                add_unsupported(
                    int(constraint),
                    block_type_at(int(constraint)),
                    "constraint",
                    "unsupported collision constraint block",
                    {"referencedBy": body_ref},
                )
        collision_bodies.append(body_entry)
        processed_shape = process_shape(shape_ref, body_ref)
        if processed_shape:
            body_entry["shape"] = processed_shape

    for index, block_type in enumerate(types):
        if block_type in COLLISION_DATA_TYPES:
            block = by_index.get(index)
            if block is not None and block.get("error"):
                add_unsupported(
                    index,
                    block_type,
                    "block",
                    "collision block could not be decoded",
                    {"error": block["error"]},
                )
            continue
        if not (
            block_type.startswith("bhk") or block_type.startswith("hk")
        ):
            continue
        if block_type in SUPPORTED_COLLISION_TYPES:
            block = by_index.get(index)
            if block is not None and block.get("error"):
                add_unsupported(
                    index,
                    block_type,
                    "block",
                    "collision block could not be decoded",
                    {"error": block["error"]},
                )
            continue
        add_unsupported(
            index, block_type, "block", "unsupported collision block type"
        )

    return {
        "objects": collision_objects,
        "bodies": collision_bodies,
        "shapes": collision_shapes,
        "unsupported": unsupported,
    }


def build_scene(
    parsed: dict,
    *,
    max_bones: int = DEFAULT_MAX_SKIN_BONES,
    max_partitions: int = DEFAULT_MAX_SKIN_PARTITIONS,
) -> dict[str, Any]:
    """Build the node tree, shape placements, and world-space bounds.

    The parser must run with scene=True and include_bounds=True so node blocks,
    shape-local bounds, and collision blocks are present. Transform rotations
    use the NIF column-major 3x3 order. World bounds are axis-aligned boxes
    around the transformed shape-local bounding box corners. Skinned shapes
    include bone names and indices; unskinned shapes set hasSkin=false and
    skin=null. The collision summary lists linked collision objects, bodies,
    shapes with bounds and material names, and explicit entries for unsupported
    collision blocks.
    """
    by_index = _block_index(parsed)
    node_blocks: dict[int, dict] = {}
    shape_blocks: dict[int, dict] = {}
    for index, block in by_index.items():
        if block.get("error"):
            continue
        if block["type"] in NODE_BLOCK_TYPES:
            node_blocks[index] = block
        elif block["type"] in GEOMETRY_BLOCK_TYPES:
            shape_blocks[index] = block

    parsed_names = parsed.get("names", {})

    def block_name(block: dict) -> str | None:
        data = block.get("data", {})
        name = data.get("name") or parsed_names.get(str(block["index"]))
        return str(name) if name else None

    node_names: dict[int, str] = {}
    for index, block in node_blocks.items():
        name = block_name(block)
        if name:
            node_names[index] = name

    raw_roots = parsed.get("format", {}).get("roots", [])
    roots: list[int] = []
    for value in raw_roots if isinstance(raw_roots, list) else []:
        if isinstance(value, int) and value not in roots:
            roots.append(value)

    nodes_out: list[dict[str, Any]] = []
    shapes_out: list[dict[str, Any]] = []
    visited_nodes: set[int] = set()
    visited_shapes: set[int] = set()
    identity = _identity_transform()

    def walk(
        index: int,
        parent_node: int | None,
        parent_world: dict[str, Any],
        depth: int,
        path: frozenset[int],
    ) -> None:
        if index in path:
            return
        block = by_index.get(index)
        if block is None:
            return
        if index in node_blocks:
            if index in visited_nodes:
                return
            visited_nodes.add(index)
            data = block.get("data", {})
            local = _local_transform(data)
            world = _compose_transforms(parent_world, local)
            child_refs = data.get("children") or []
            children = [
                int(child)
                for child in child_refs
                if isinstance(child, int) and child in by_index
            ]
            entry: dict[str, Any] = {
                "index": index,
                "type": block["type"],
            }
            name = block_name(block)
            if name:
                entry["name"] = name
            entry.update(
                {
                    "parent": parent_node,
                    "depth": depth,
                    "children": children,
                    "local": _transform_output(local),
                    "world": _transform_output(world),
                }
            )
            nodes_out.append(entry)
            next_path = path | {index}
            for child in children:
                walk(child, index, world, depth + 1, next_path)
        elif index in shape_blocks:
            if index in visited_shapes:
                return
            visited_shapes.add(index)
            data = block.get("data", {})
            local = _local_transform(data)
            world = _compose_transforms(parent_world, local)
            entry = {
                "index": index,
                "type": block["type"],
            }
            name = block_name(block)
            if name:
                entry["name"] = name
            entry["parent"] = parent_node
            if parent_node is not None and parent_node in node_names:
                entry["parentName"] = node_names[parent_node]
            entry["depth"] = depth
            entry["local"] = _transform_output(local)
            entry["world"] = _transform_output(world)
            bounds = _shape_local_bounds(parsed, by_index, block)
            if bounds is not None:
                entry["bounds"] = bounds
                world_bounds = _world_bounds(bounds, world)
                if world_bounds is not None:
                    entry["worldBounds"] = world_bounds
            entry["shader"] = None
            entry["shadowFlags"] = {
                "castShadows": None,
                "receivesShadows": None,
            }
            if data.get("shader") is not None:
                shader = _scene_shader(parsed, by_index, int(data["shader"]))
                entry["shader"] = shader
                entry["shadowFlags"] = {
                    "castShadows": shader.get("castShadows"),
                    "receivesShadows": shader.get("receivesShadows"),
                }
            skin_info = resolve_skin_info(
                parsed,
                data,
                max_bones=max_bones,
                max_partitions=max_partitions,
                by_index=by_index,
            )
            entry["hasSkin"] = bool(skin_info.get("hasSkin"))
            entry["skin"] = skin_info if skin_info.get("hasSkin") else None
            if data.get("alphaProperty") is not None:
                entry["alphaProperty"] = _ref_info(
                    parsed, int(data["alphaProperty"])
                )
            if data.get("geometryData") is not None:
                entry["geometryData"] = _ref_info(
                    parsed, int(data["geometryData"])
                )
            shapes_out.append(entry)

    for root in roots:
        walk(root, None, identity, 0, frozenset())
    for index in sorted(node_blocks):
        if index not in visited_nodes:
            walk(index, None, identity, 0, frozenset())
    for index in sorted(shape_blocks):
        if index not in visited_shapes:
            walk(index, None, identity, 0, frozenset())

    collision = _build_collision_summary(
        parsed, by_index, nodes_out, shapes_out
    )
    return {
        "roots": roots,
        "nodes": nodes_out,
        "shapes": shapes_out,
        "collision": collision,
    }


def find_blocks(
    parsed: dict,
    block_type: str | None = None,
    limit: int = 20,
    max_chars: int = 16000,
) -> dict:
    """Return enriched blocks, optionally filtered by exact type or group."""
    types = parsed.get("blockTypes", [])
    counts = Counter(types)
    parsed_blocks = parsed.get("parsed", [])
    cap = max(1, min(int(limit), 100))

    selector = (block_type or "").strip()
    if selector in ("", "*", "all"):
        candidates = parsed_blocks
        selector_kind = "all-decoded"
    elif selector == "controllers":
        candidates = [b for b in parsed_blocks if b["type"].endswith("Controller")]
        selector_kind = "controllers"
    elif selector == "shaders":
        candidates = [b for b in parsed_blocks if b["type"] in SHADER_PROPERTY_TYPES]
        selector_kind = "shaders"
    elif selector in ("geometry", "shapes"):
        candidates = [b for b in parsed_blocks if b["type"] in GEOMETRY_BLOCK_TYPES]
        selector_kind = "geometry"
    else:
        exact = selector.lower()
        candidates = [b for b in parsed_blocks if b["type"].lower() == exact]
        selector_kind = "exact"

    matched_total = len(candidates)
    by_index = _block_index(parsed)
    results: list[dict] = []
    truncated = False
    used = 0
    budget = max(1000, min(int(max_chars), 60000))
    for block in candidates:
        if len(results) >= cap:
            truncated = True
            break
        view = enrich_block(parsed, block, by_index)
        piece = _json_len(view)
        if results and used + piece > budget:
            truncated = True
            break
        results.append(view)
        used += piece + 2

    out: dict[str, Any] = {
        "ok": True,
        "matchedBlocks": matched_total,
        "returnedBlocks": len(results),
        "truncated": truncated,
        "blocks": results,
    }
    if selector_kind == "exact" and matched_total == 0:
        wanted = selector.lower()
        type_in_file = counts.get(selector) or next(
            (count for name, count in counts.items() if name.lower() == wanted), 0
        )
        out["typeInFile"] = type_in_file
        decoded_types = sorted({block["type"] for block in parsed_blocks})
        if type_in_file:
            out["indices"] = [
                index for index, name in enumerate(types) if name.lower() == wanted
            ][:50]
            out["hint"] = (
                "This block type exists in the file but is not decoded. Use "
                "block_type='controllers', 'shaders', 'geometry', or a type from decodedTypes."
            )
        else:
            out["hint"] = (
                "No block of that type exists in the file. Use block_type='controllers', "
                "'shaders', 'geometry', or a type from decodedTypes."
            )
        out["decodedTypes"] = decoded_types
    return out


def _json_len(value: dict) -> int:
    import json

    return len(json.dumps(value, ensure_ascii=False))
