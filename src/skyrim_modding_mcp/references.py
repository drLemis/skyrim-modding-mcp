"""Raw record-boundary scanning of Bethesda plugin files for reverse lookups."""

from __future__ import annotations

import mmap
import struct
import zlib
from pathlib import Path

GROUP_MAGIC = b"GRUP"
HEADER_MAGIC = b"TES4"
HEADER_SIZE = 24
COMPRESSED_FLAG = 0x00040000


def scan_plugin_references(
    path: Path,
    pattern: bytes,
    signature_filter: bytes | None = None,
) -> tuple[list[dict], int, str | None]:
    """Return (hits, records_scanned, error).

    Each hit is {"rawFormId": int, "signature": str, "compressed": bool}.
    The walk reads only the 24-byte record and group headers with struct and
    searches record payload bytes with mmap.find. Compressed records are
    decompressed with zlib before the search.
    """
    hits: list[dict] = []
    records = 0
    try:
        with open(path, "rb") as handle:
            try:
                mm = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
            except ValueError:
                return hits, records, "file is empty"
            try:
                length = len(mm)
                if length < HEADER_SIZE or mm[0:4] != HEADER_MAGIC:
                    return hits, records, "missing TES4 header"
                header_size = struct.unpack_from("<I", mm, 4)[0]
                position = HEADER_SIZE + header_size
                stack: list[tuple[int, int]] = [(position, length)]
                while stack:
                    start, end = stack.pop()
                    while start + HEADER_SIZE <= end:
                        signature = mm[start : start + 4]
                        if signature == GROUP_MAGIC:
                            size = struct.unpack_from("<I", mm, start + 4)[0]
                            if size < HEADER_SIZE or start + size > end:
                                break
                            stack.append((start + HEADER_SIZE, start + size))
                            start += size
                            continue
                        data_size = struct.unpack_from("<I", mm, start + 4)[0]
                        record_end = start + HEADER_SIZE + data_size
                        if record_end > end:
                            break
                        records += 1
                        if signature_filter is None or signature == signature_filter:
                            flags = struct.unpack_from("<I", mm, start + 8)[0]
                            data_start = start + HEADER_SIZE
                            found = False
                            compressed = bool(flags & COMPRESSED_FLAG)
                            if compressed:
                                try:
                                    raw = zlib.decompress(mm[data_start + 4 : record_end])
                                    found = pattern in raw
                                except zlib.error:
                                    found = False
                            else:
                                found = mm.find(pattern, data_start, record_end) >= 0
                            if found:
                                raw_form_id = struct.unpack_from("<I", mm, start + 12)[0]
                                hits.append(
                                    {
                                        "rawFormId": int(raw_form_id),
                                        "signature": signature.decode("ascii", "replace"),
                                        "compressed": compressed,
                                    }
                                )
                        start = record_end
            finally:
                mm.close()
    except OSError as exc:
        return hits, records, str(exc)
    return hits, records, None
