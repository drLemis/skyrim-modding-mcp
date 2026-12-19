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


def parse_nif(data: bytes) -> dict:
    """Parse a Skyrim SE NIF into a compact JSON-ready dictionary."""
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
        if parser is None:
            continue
        try:
            reader = _Reader(block_bytes)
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
        if key in ("name", "target", "interpolator", "data", "textureSet"):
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
    """Compact overview of a parsed NIF: format, type counts, controllers, shaders."""
    types = parsed.get("blockTypes", [])
    counts = Counter(types)
    by_index = _block_index(parsed)
    controllers: list[dict] = []
    shaders: list[dict] = []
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
    return {
        "format": small_format,
        "blockCounts": dict(counts.most_common()),
        "decodedBlockCount": len(parsed.get("parsed", [])),
        "incompleteBlocks": incomplete,
        "controllers": controllers,
        "shaders": shaders,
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
                "block_type='controllers', 'shaders', or a type from decodedTypes."
            )
        else:
            out["hint"] = (
                "No block of that type exists in the file. Use block_type='controllers', "
                "'shaders', or a type from decodedTypes."
            )
        out["decodedTypes"] = decoded_types
    return out


def _json_len(value: dict) -> int:
    import json

    return len(json.dumps(value, ensure_ascii=False))
