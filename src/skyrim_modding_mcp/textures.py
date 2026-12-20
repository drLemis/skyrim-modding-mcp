"""Direct DDS header parsing and VRAM estimation."""

from __future__ import annotations

import struct

DDS_MAGIC = b"DDS "
DDS_HEADER_SIZE = 124
DDS_PIXELFORMAT_SIZE = 32
DDS_MIN_HEADER_BYTES = 128
DDS_DX10_HEADER_BYTES = 20
DDS_DX10_TOTAL_BYTES = DDS_MIN_HEADER_BYTES + DDS_DX10_HEADER_BYTES

DDSD_CAPS = 0x1
DDSD_HEIGHT = 0x2
DDSD_WIDTH = 0x4
DDSD_PITCH = 0x8
DDSD_PIXELFORMAT = 0x1000
DDSD_MIPMAPCOUNT = 0x20000
DDSD_LINEARSIZE = 0x80000
DDSD_DEPTH = 0x800000

DDPF_ALPHAPIXELS = 0x1
DDPF_ALPHA = 0x2
DDPF_FOURCC = 0x4
DDPF_RGB = 0x40
DDPF_YUV = 0x200
DDPF_LUMINANCE = 0x20000

DDSCAPS2_CUBEMAP = 0x200
DDSCAPS2_VOLUME = 0x200000

DX10_RESOURCE_MISC_TEXTURECUBE = 0x4

MAX_DDS_DIMENSION = 65536
MAX_DDS_MIP_COUNT = 32

# FourCC name -> (reported format, block compression family, bytes per 4x4 block)
_LEGACY_FOURCC: dict[bytes, tuple[str, str, int]] = {
    b"DXT1": ("DXT1", "BC1", 8),
    b"DXT2": ("DXT2", "BC2", 16),
    b"DXT3": ("DXT3", "BC2", 16),
    b"DXT4": ("DXT4", "BC3", 16),
    b"DXT5": ("DXT5", "BC3", 16),
    b"ATI1": ("ATI1", "BC4", 8),
    b"BC4U": ("BC4U", "BC4", 8),
    b"BC4S": ("BC4S", "BC4", 8),
    b"ATI2": ("ATI2", "BC5", 16),
    b"BC5U": ("BC5U", "BC5", 16),
    b"BC5S": ("BC5S", "BC5", 16),
}

# DXGI_FORMAT value -> (name, bits per pixel for uncompressed, block family, block bytes)
_DXGI_FORMATS: dict[int, tuple[str, int | None, str | None, int | None]] = {
    1: ("R32G32B32A32_TYPELESS", 128, None, None),
    2: ("R32G32B32A32_FLOAT", 128, None, None),
    3: ("R32G32B32A32_UINT", 128, None, None),
    4: ("R32G32B32A32_SINT", 128, None, None),
    5: ("R32G32B32_TYPELESS", 96, None, None),
    6: ("R32G32B32_FLOAT", 96, None, None),
    7: ("R32G32B32_UINT", 96, None, None),
    8: ("R32G32B32_SINT", 96, None, None),
    9: ("R16G16B16A16_TYPELESS", 64, None, None),
    10: ("R16G16B16A16_FLOAT", 64, None, None),
    11: ("R16G16B16A16_UNORM", 64, None, None),
    12: ("R16G16B16A16_UINT", 64, None, None),
    13: ("R16G16B16A16_SNORM", 64, None, None),
    14: ("R16G16B16A16_SINT", 64, None, None),
    15: ("R32G32_TYPELESS", 64, None, None),
    16: ("R32G32_FLOAT", 64, None, None),
    17: ("R32G32_UINT", 64, None, None),
    18: ("R32G32_SINT", 64, None, None),
    19: ("R32G8X24_TYPELESS", 64, None, None),
    20: ("D32_FLOAT_S8X24_UINT", 64, None, None),
    21: ("R32_FLOAT_X8X24_TYPELESS", 64, None, None),
    22: ("X32_TYPELESS_G8X24_UINT", 64, None, None),
    23: ("R10G10B10A2_TYPELESS", 32, None, None),
    24: ("R10G10B10A2_UNORM", 32, None, None),
    25: ("R10G10B10A2_UINT", 32, None, None),
    26: ("R11G11B10_FLOAT", 32, None, None),
    27: ("R8G8B8A8_TYPELESS", 32, None, None),
    28: ("R8G8B8A8_UNORM", 32, None, None),
    29: ("R8G8B8A8_UNORM_SRGB", 32, None, None),
    30: ("R8G8B8A8_UINT", 32, None, None),
    31: ("R8G8B8A8_SNORM", 32, None, None),
    32: ("R8G8B8A8_SINT", 32, None, None),
    33: ("R16G16_TYPELESS", 32, None, None),
    34: ("R16G16_FLOAT", 32, None, None),
    35: ("R16G16_UNORM", 32, None, None),
    36: ("R16G16_UINT", 32, None, None),
    37: ("R16G16_SNORM", 32, None, None),
    38: ("R16G16_SINT", 32, None, None),
    39: ("R32_TYPELESS", 32, None, None),
    40: ("D32_FLOAT", 32, None, None),
    41: ("R32_FLOAT", 32, None, None),
    42: ("R32_UINT", 32, None, None),
    43: ("R32_SINT", 32, None, None),
    44: ("R24G8_TYPELESS", 32, None, None),
    45: ("D24_UNORM_S8_UINT", 32, None, None),
    46: ("R24_UNORM_X8_TYPELESS", 32, None, None),
    47: ("X24_TYPELESS_G8_UINT", 32, None, None),
    48: ("R8G8_TYPELESS", 16, None, None),
    49: ("R8G8_UNORM", 16, None, None),
    50: ("R8G8_UINT", 16, None, None),
    51: ("R8G8_SNORM", 16, None, None),
    52: ("R8G8_SINT", 16, None, None),
    53: ("R16_TYPELESS", 16, None, None),
    54: ("R16_FLOAT", 16, None, None),
    55: ("D16_UNORM", 16, None, None),
    56: ("R16_UNORM", 16, None, None),
    57: ("R16_UINT", 16, None, None),
    58: ("R16_SNORM", 16, None, None),
    59: ("R16_SINT", 16, None, None),
    60: ("R8_TYPELESS", 8, None, None),
    61: ("R8_UNORM", 8, None, None),
    62: ("R8_UINT", 8, None, None),
    63: ("R8_SNORM", 8, None, None),
    64: ("R8_SINT", 8, None, None),
    65: ("A8_UNORM", 8, None, None),
    66: ("R1_UNORM", 1, None, None),
    67: ("R9G9B9E5_SHAREDEXP", 32, None, None),
    68: ("R8G8_B8G8_UNORM", 32, None, None),
    69: ("G8R8_G8B8_UNORM", 32, None, None),
    70: ("BC1_TYPELESS", 4, "BC1", 8),
    71: ("BC1_UNORM", 4, "BC1", 8),
    72: ("BC1_UNORM_SRGB", 4, "BC1", 8),
    73: ("BC2_TYPELESS", 8, "BC2", 16),
    74: ("BC2_UNORM", 8, "BC2", 16),
    75: ("BC2_UNORM_SRGB", 8, "BC2", 16),
    76: ("BC3_TYPELESS", 8, "BC3", 16),
    77: ("BC3_UNORM", 8, "BC3", 16),
    78: ("BC3_UNORM_SRGB", 8, "BC3", 16),
    79: ("BC4_TYPELESS", 4, "BC4", 8),
    80: ("BC4_UNORM", 4, "BC4", 8),
    81: ("BC4_SNORM", 4, "BC4", 8),
    82: ("BC5_TYPELESS", 8, "BC5", 16),
    83: ("BC5_UNORM", 8, "BC5", 16),
    84: ("BC5_SNORM", 8, "BC5", 16),
    85: ("B5G6R5_UNORM", 16, None, None),
    86: ("B5G5R5A1_UNORM", 16, None, None),
    87: ("B8G8R8A8_UNORM", 32, None, None),
    88: ("B8G8R8X8_UNORM", 32, None, None),
    89: ("R10G10B10_XR_BIAS_A2_UNORM", 32, None, None),
    90: ("B8G8R8A8_TYPELESS", 32, None, None),
    91: ("B8G8R8A8_UNORM_SRGB", 32, None, None),
    92: ("B8G8R8X8_TYPELESS", 32, None, None),
    93: ("B8G8R8X8_UNORM_SRGB", 32, None, None),
    94: ("BC6H_TYPELESS", 8, "BC6H", 16),
    95: ("BC6H_UF16", 8, "BC6H", 16),
    96: ("BC6H_SF16", 8, "BC6H", 16),
    97: ("BC7_TYPELESS", 8, "BC7", 16),
    98: ("BC7_UNORM", 8, "BC7", 16),
    99: ("BC7_UNORM_SRGB", 8, "BC7", 16),
    100: ("AYUV", 32, None, None),
    101: ("Y410", 32, None, None),
    102: ("Y416", 64, None, None),
    115: ("B4G8R8A8_UNORM", 32, None, None),
    116: ("B4G8R8A8_UNORM_SRGB", 32, None, None),
}


class DdsError(ValueError):
    """Raised when DDS header data is invalid or unsupported."""


def _format_from_rgb_masks(
    bit_count: int, red: int, green: int, blue: int, alpha: int
) -> str:
    if bit_count == 32:
        if red == 0x00FF0000 and green == 0x0000FF00 and blue == 0x000000FF:
            return "BGRA8" if alpha == 0xFF000000 else "BGRX8"
        if red == 0x000000FF and green == 0x0000FF00 and blue == 0x00FF0000:
            return "RGBA8" if alpha == 0xFF000000 else "RGBX8"
        if red == 0x3FF00000 and green == 0x000FFC00 and blue == 0x000003FF:
            return "RGB10A2"
        return f"RGB{bit_count}"
    if bit_count == 24:
        if red == 0x00FF0000 and green == 0x0000FF00 and blue == 0x000000FF:
            return "BGR8"
        if red == 0x000000FF and green == 0x0000FF00 and blue == 0x00FF0000:
            return "RGB8"
        return "RGB24"
    if bit_count == 16:
        if red == 0xF800 and green == 0x07E0 and blue == 0x001F:
            return "RGB565"
        if red == 0x001F and green == 0x07E0 and blue == 0xF800:
            return "BGR565"
        if red == 0x7C00 and green == 0x03E0 and blue == 0x001F:
            return "RGBA5551" if alpha else "RGB555"
        if red == 0x0F00 and green == 0x00F0 and blue == 0x000F:
            return "RGBA4444" if alpha else "RGB444"
        return "RGB16"
    if bit_count == 8:
        return "RGB8"
    return f"RGB{bit_count}"


def _parse_pixel_format(
    pf_flags: int, fourcc_raw: bytes, bit_count: int, masks: tuple[int, int, int, int]
) -> tuple[str, int, str | None, int | None, str | None, int | None]:
    """Return (format, bits_per_pixel, block_compression, block_bytes, fourcc, dxgi)."""
    red, green, blue, alpha = masks
    fourcc = fourcc_raw.rstrip(b"\x00")
    if pf_flags & DDPF_FOURCC or fourcc:
        if not fourcc:
            raise DdsError("invalid DDS pixel format: FOURCC flag set with an empty FourCC.")
        if fourcc == b"DX10":
            # Handled by the caller so it can read the extra DX10 header.
            return ("DX10", 0, None, None, "DX10", None)
        info = _LEGACY_FOURCC.get(fourcc)
        if info is None:
            text = fourcc.decode("ascii", "replace")
            raise DdsError(f"unsupported DDS FourCC '{text}'.")
        name, family, block_bytes = info
        bpp = block_bytes * 8 // 16
        return (name, bpp, family, block_bytes, fourcc.decode("ascii"), None)

    if pf_flags & DDPF_RGB:
        if bit_count not in (8, 16, 24, 32, 48, 64, 96, 128):
            raise DdsError(f"invalid DDS RGB bit count {bit_count}.")
        name = _format_from_rgb_masks(bit_count, red, green, blue, alpha)
        return (name, bit_count, None, None, None, None)

    if pf_flags & DDPF_LUMINANCE:
        if bit_count == 8:
            name = "A4L4" if alpha == 0xF0 and red == 0x0F else "L8"
            return (name, 8, None, None, None, None)
        if bit_count == 16:
            if alpha and red == 0x00FF:
                return ("A8L8", 16, None, None, None, None)
            return ("L16", 16, None, None, None, None)
        raise DdsError(f"invalid DDS luminance bit count {bit_count}.")

    if pf_flags & DDPF_ALPHA:
        if bit_count in (8, 16):
            return (f"A{bit_count}", bit_count, None, None, None, None)
        raise DdsError(f"invalid DDS alpha bit count {bit_count}.")

    if pf_flags & DDPF_YUV:
        raise DdsError("unsupported DDS YUV pixel format.")

    raise DdsError(
        "invalid DDS pixel format: expected FOURCC, RGB, luminance, or alpha flags."
    )


def _parse_dx10_format(dxgi_format: int) -> tuple[str, int, str | None, int | None]:
    info = _DXGI_FORMATS.get(dxgi_format)
    if info is None:
        raise DdsError(f"unsupported DXGI format {dxgi_format} in DDS DX10 header.")
    name, bpp, family, block_bytes = info
    assert bpp is not None
    return name, bpp, family, block_bytes


def estimate_vram_bytes(
    width: int,
    height: int,
    depth: int,
    mip_count: int,
    bits_per_pixel: int,
    block_bytes: int | None,
    faces: int,
) -> int:
    """Estimate the stored size of every mip level across all faces."""
    total = 0
    for level in range(mip_count):
        mip_width = max(1, width >> level)
        mip_height = max(1, height >> level)
        mip_depth = max(1, depth >> level)
        if block_bytes is not None:
            blocks_x = (mip_width + 3) // 4
            blocks_y = (mip_height + 3) // 4
            level_bytes = blocks_x * blocks_y * block_bytes * mip_depth
        else:
            level_bytes = max(1, (mip_width * mip_height * mip_depth * bits_per_pixel + 7) // 8)
        total += level_bytes * faces
    return total


def parse_dds(data: bytes | bytearray | memoryview) -> dict:
    """Parse a DDS header and return compact texture metadata.

    The reader validates the magic, legacy header, pixel format, optional DX10
    header, and dimensions. It does not require pixel payload bytes to be present.
    """
    raw = bytes(data)
    if len(raw) < 4 or raw[:4] != DDS_MAGIC:
        raise DdsError("not a DDS file: missing 'DDS ' magic.")
    if len(raw) < DDS_MIN_HEADER_BYTES:
        raise DdsError(
            f"truncated DDS header: need at least {DDS_MIN_HEADER_BYTES} bytes, got {len(raw)}."
        )

    (
        header_size,
        flags,
        height,
        width,
        _pitch_or_linear_size,
        raw_depth,
        raw_mip_count,
    ) = struct.unpack_from("<7I", raw, 4)
    if header_size != DDS_HEADER_SIZE:
        raise DdsError(
            f"invalid DDS header size {header_size}; expected {DDS_HEADER_SIZE}."
        )

    (
        pf_size,
        pf_flags,
        fourcc_raw,
        bit_count,
        red_mask,
        green_mask,
        blue_mask,
        alpha_mask,
    ) = struct.unpack_from("<II4sIIIII", raw, 76)
    if pf_size != DDS_PIXELFORMAT_SIZE:
        raise DdsError(
            f"invalid DDS pixel format size {pf_size}; expected {DDS_PIXELFORMAT_SIZE}."
        )

    caps2 = struct.unpack_from("<I", raw, 112)[0]

    if width == 0 or height == 0:
        raise DdsError(f"invalid DDS dimensions {width}x{height}: width and height must be positive.")
    if width > MAX_DDS_DIMENSION or height > MAX_DDS_DIMENSION:
        raise DdsError(
            f"invalid DDS dimensions {width}x{height}: maximum is {MAX_DDS_DIMENSION}."
        )

    depth = raw_depth if raw_depth > 0 else 1
    if depth > MAX_DDS_DIMENSION:
        raise DdsError(
            f"invalid DDS depth {depth}: maximum is {MAX_DDS_DIMENSION}."
        )

    mip_count = raw_mip_count if raw_mip_count > 0 and (flags & DDSD_MIPMAPCOUNT or raw_mip_count > 1) else 1
    if mip_count > MAX_DDS_MIP_COUNT:
        raise DdsError(
            f"invalid DDS mip count {mip_count}: maximum is {MAX_DDS_MIP_COUNT}."
        )

    cubemap = bool(caps2 & DDSCAPS2_CUBEMAP)
    array_size = 1
    dxgi_format: int | None = None
    resource_dimension: int | None = None
    fourcc_text: str | None = None

    if fourcc_raw.rstrip(b"\x00") == b"DX10":
        if len(raw) < DDS_DX10_TOTAL_BYTES:
            raise DdsError(
                f"truncated DDS DX10 header: need at least {DDS_DX10_TOTAL_BYTES} bytes, "
                f"got {len(raw)}."
            )
        (
            dxgi_format,
            resource_dimension,
            misc_flag,
            raw_array_size,
            _misc_flags2,
        ) = struct.unpack_from("<5I", raw, 128)
        format_name, bits_per_pixel, block_family, block_bytes = _parse_dx10_format(
            dxgi_format
        )
        cubemap = bool(misc_flag & DX10_RESOURCE_MISC_TEXTURECUBE)
        array_size = raw_array_size if raw_array_size > 0 else 1
        fourcc_text = "DX10"
    else:
        format_name, bits_per_pixel, block_family, block_bytes, fourcc_text, _ = (
            _parse_pixel_format(
                pf_flags, fourcc_raw, bit_count, (red_mask, green_mask, blue_mask, alpha_mask)
            )
        )

    faces = (6 if cubemap else 1) * array_size
    vram_bytes = estimate_vram_bytes(
        width,
        height,
        depth,
        mip_count,
        bits_per_pixel,
        block_bytes,
        faces,
    )

    out: dict = {
        "width": width,
        "height": height,
        "depth": depth,
        "dimensions": {"width": width, "height": height, "depth": depth},
        "format": format_name,
        "formatKind": "block" if block_bytes is not None else "uncompressed",
        "bitsPerPixel": bits_per_pixel,
        "mipCount": mip_count,
        "cubemap": cubemap,
        "faces": faces,
        "arraySize": array_size,
        "estimatedVramBytes": vram_bytes,
        "estimatedVramMb": round(vram_bytes / (1024 * 1024), 3),
    }
    if block_family is not None:
        out["blockCompression"] = block_family
        out["blockBytes"] = block_bytes
    if fourcc_text is not None:
        out["fourCC"] = fourcc_text
    if dxgi_format is not None:
        out["dxgiFormat"] = dxgi_format
    if resource_dimension is not None:
        out["resourceDimension"] = resource_dimension
    return out
