"""Raw record-boundary scanning of Bethesda plugin files for reverse lookups."""

from __future__ import annotations

import bisect
import hashlib
import mmap
import os
import re
import struct
import sys
import threading
import zlib
from array import array
from dataclasses import dataclass
from pathlib import Path

GROUP_MAGIC = b"GRUP"
HEADER_MAGIC = b"TES4"
HEADER_SIZE = 24
COMPRESSED_FLAG = 0x00040000

BOUNDS_VERSION = 1
BOUNDS_MAGIC = b"SKRBND01"
# magic, version, plugin size, plugin mtime_ns, record count
BOUNDS_HEADER = struct.Struct("<8sIQQQ")
# Per record: start, data_start, data_end (u64 each), raw FormID (u32),
# signature (4 bytes), compressed flag (u8).
BOUNDS_RECORD_BYTES = 8 * 3 + 4 + 4 + 1
# Chunked whole-file search: bounds each C-level mmap.find call so other
# Python threads can run between chunks.
SEARCH_CHUNK_BYTES = 1 << 20


class BoundsError(Exception):
    """Raised when a plugin file cannot be parsed into record bounds."""


@dataclass(slots=True)
class RecordBounds:
    """Compact record-boundary table for one plugin file."""

    plugin_size: int
    plugin_mtime_ns: int
    offsets: array
    data_starts: array
    data_ends: array
    raw_form_ids: array
    signatures: bytes
    compressed: bytes

    @property
    def count(self) -> int:
        return len(self.offsets)

    def signature_at(self, index: int) -> bytes:
        start = index * 4
        return self.signatures[start : start + 4]


def bounds_file_path(bounds_root: Path, plugin_name: str) -> Path:
    """Return the cache file path for one plugin's record bounds."""
    key = str(plugin_name).strip().lower()
    stem = re.sub(r"[^a-z0-9._-]+", "_", key)[:64].strip("._") or "plugin"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]
    return bounds_root / f"{stem}-{digest}.bounds"


def clear_bounds_cache(bounds_root: Path) -> None:
    """Remove cached bounds files for a full rebuild."""
    try:
        children = list(bounds_root.iterdir())
    except OSError:
        return
    for child in children:
        try:
            if child.is_file() and (
                child.name.endswith(".bounds") or ".bounds.tmp-" in child.name
            ):
                child.unlink()
        except OSError:
            continue


def _collect_bounds(mm: mmap.mmap) -> RecordBounds:
    length = len(mm)
    if length < HEADER_SIZE or mm[0:4] != HEADER_MAGIC:
        raise BoundsError("missing TES4 header")
    header_size = struct.unpack_from("<I", mm, 4)[0]
    offsets: list[int] = []
    data_starts: list[int] = []
    data_ends: list[int] = []
    raw_form_ids: list[int] = []
    signatures = bytearray()
    compressed = bytearray()

    def walk(start: int, end: int) -> None:
        position = start
        while position + HEADER_SIZE <= end:
            signature = mm[position : position + 4]
            if signature == GROUP_MAGIC:
                size = struct.unpack_from("<I", mm, position + 4)[0]
                if size < HEADER_SIZE or position + size > end:
                    break
                walk(position + HEADER_SIZE, position + size)
                position += size
                continue
            data_size = struct.unpack_from("<I", mm, position + 4)[0]
            record_end = position + HEADER_SIZE + data_size
            if record_end > end:
                break
            flags = struct.unpack_from("<I", mm, position + 8)[0]
            raw_form_id = struct.unpack_from("<I", mm, position + 12)[0]
            offsets.append(position)
            data_starts.append(position + HEADER_SIZE)
            data_ends.append(record_end)
            raw_form_ids.append(raw_form_id)
            signatures.extend(signature)
            compressed.append(1 if flags & COMPRESSED_FLAG else 0)
            position = record_end

    walk(HEADER_SIZE + header_size, length)
    return RecordBounds(
        plugin_size=length,
        plugin_mtime_ns=0,
        offsets=array("Q", offsets),
        data_starts=array("Q", data_starts),
        data_ends=array("Q", data_ends),
        raw_form_ids=array("I", raw_form_ids),
        signatures=bytes(signatures),
        compressed=bytes(compressed),
    )


def build_bounds(plugin_path: Path) -> RecordBounds:
    """Parse one plugin file into record boundaries."""
    st = plugin_path.stat()
    with open(plugin_path, "rb") as handle:
        try:
            mm = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
        except ValueError as exc:
            raise BoundsError("file is empty") from exc
        try:
            bounds = _collect_bounds(mm)
        finally:
            mm.close()
    bounds.plugin_size = int(st.st_size)
    bounds.plugin_mtime_ns = int(st.st_mtime_ns)
    return bounds


def _array_bytes(values: array) -> bytes:
    if sys.byteorder != "little":
        copy = array(values.typecode, values)
        copy.byteswap()
        return copy.tobytes()
    return values.tobytes()


def _array_from(data: memoryview | bytes, typecode: str, count: int) -> array:
    values = array(typecode)
    values.frombytes(bytes(data))
    if sys.byteorder != "little":
        values.byteswap()
    if len(values) != count:
        raise BoundsError("truncated bounds cache")
    return values


def write_bounds(cache_path: Path, bounds: RecordBounds) -> None:
    """Write a bounds cache file atomically."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_path.with_name(
        f"{cache_path.name}.tmp-{os.getpid()}-{threading.get_ident()}"
    )
    try:
        with open(tmp, "wb") as handle:
            handle.write(
                BOUNDS_HEADER.pack(
                    BOUNDS_MAGIC,
                    BOUNDS_VERSION,
                    int(bounds.plugin_size),
                    int(bounds.plugin_mtime_ns),
                    bounds.count,
                )
            )
            handle.write(_array_bytes(bounds.offsets))
            handle.write(_array_bytes(bounds.data_starts))
            handle.write(_array_bytes(bounds.data_ends))
            handle.write(_array_bytes(bounds.raw_form_ids))
            handle.write(bounds.signatures)
            handle.write(bounds.compressed)
        os.replace(tmp, cache_path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def read_bounds(cache_path: Path, plugin_path: Path) -> RecordBounds | None:
    """Return cached bounds when the cache matches the plugin size and mtime."""
    try:
        st = plugin_path.stat()
        raw = cache_path.read_bytes()
    except OSError:
        return None
    if len(raw) < BOUNDS_HEADER.size:
        return None
    try:
        magic, version, size, mtime_ns, count = BOUNDS_HEADER.unpack_from(raw, 0)
    except struct.error:
        return None
    if magic != BOUNDS_MAGIC or version != BOUNDS_VERSION:
        return None
    if int(size) != int(st.st_size) or int(mtime_ns) != int(st.st_mtime_ns):
        return None
    expected = BOUNDS_HEADER.size + int(count) * BOUNDS_RECORD_BYTES
    if len(raw) != expected:
        return None
    view = memoryview(raw)
    position = BOUNDS_HEADER.size
    records = int(count)

    def take_array(typecode: str) -> array:
        nonlocal position
        width = 8 if typecode in ("Q", "q") else 4
        end = position + records * width
        values = _array_from(view[position:end], typecode, records)
        position = end
        return values

    try:
        offsets = take_array("Q")
        data_starts = take_array("Q")
        data_ends = take_array("Q")
        raw_form_ids = take_array("I")
        sig_end = position + records * 4
        signatures = bytes(view[position:sig_end])
        position = sig_end
        compressed = bytes(view[position : position + records])
        position += records
    except (BoundsError, ValueError):
        return None
    finally:
        view.release()
    if position != len(raw):
        return None
    return RecordBounds(
        plugin_size=int(size),
        plugin_mtime_ns=int(mtime_ns),
        offsets=offsets,
        data_starts=data_starts,
        data_ends=data_ends,
        raw_form_ids=raw_form_ids,
        signatures=signatures,
        compressed=compressed,
    )


def ensure_bounds(plugin_path: Path, cache_path: Path) -> RecordBounds:
    """Return valid bounds, building and caching them when missing or stale."""
    cached = read_bounds(cache_path, plugin_path)
    if cached is not None:
        return cached
    bounds = build_bounds(plugin_path)
    try:
        write_bounds(cache_path, bounds)
    except OSError:
        pass
    return bounds


def _iter_pattern_offsets(
    mm: mmap.mmap, pattern: bytes, length: int
):
    """Yield every whole-file match offset for pattern using bounded searches."""
    width = len(pattern)
    if width == 0 or width > length:
        return
    overlap = width - 1
    scan_from = 0
    while scan_from < length:
        chunk_end = min(length, scan_from + SEARCH_CHUNK_BYTES)
        if chunk_end - scan_from < width:
            break
        position = scan_from
        while True:
            position = mm.find(pattern, position, chunk_end)
            if position < 0:
                break
            yield position
            position += 1
        if chunk_end >= length:
            break
        scan_from = chunk_end - overlap


def _scan_with_bounds(
    path: Path,
    pattern: bytes,
    signature_filter: bytes | None,
    bounds: RecordBounds,
) -> tuple[list[dict], int, str | None] | None:
    """Scan a plugin with bounds; return None when the file changed under us."""
    hits: list[dict] = []
    records = bounds.count
    try:
        with open(path, "rb") as handle:
            try:
                mm = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
            except ValueError:
                return None
            try:
                if len(mm) != bounds.plugin_size:
                    return None
                found: set[int] = set()
                starts = bounds.data_starts
                ends = bounds.data_ends
                compressed = bounds.compressed
                raw_ids = bounds.raw_form_ids
                signatures = bounds.signatures
                width = len(pattern)
                for position in _iter_pattern_offsets(mm, pattern, len(mm)):
                    index = bisect.bisect_right(starts, position) - 1
                    if (
                        index >= 0
                        and position + width <= ends[index]
                        and not compressed[index]
                        and index not in found
                    ):
                        sig_start = index * 4
                        signature = signatures[sig_start : sig_start + 4]
                        if signature_filter is None or signature == signature_filter:
                            found.add(index)
                            hits.append(
                                {
                                    "rawFormId": int(raw_ids[index]),
                                    "signature": signature.decode("ascii", "replace"),
                                    "compressed": False,
                                }
                            )
                for index in range(records):
                    if not compressed[index] or index in found:
                        continue
                    sig_start = index * 4
                    signature = signatures[sig_start : sig_start + 4]
                    if signature_filter is not None and signature != signature_filter:
                        continue
                    data_start = int(starts[index])
                    data_end = int(ends[index])
                    if data_end - data_start < 4:
                        continue
                    try:
                        logical = zlib.decompress(mm[data_start + 4 : data_end])
                    except zlib.error:
                        continue
                    if pattern in logical:
                        found.add(index)
                        hits.append(
                            {
                                "rawFormId": int(raw_ids[index]),
                                "signature": signature.decode("ascii", "replace"),
                                "compressed": True,
                            }
                        )
            finally:
                mm.close()
    except OSError as exc:
        return hits, records, str(exc)
    return hits, records, None


def _scan_plugin_walk(
    path: Path,
    pattern: bytes,
    signature_filter: bytes | None = None,
) -> tuple[list[dict], int, str | None]:
    """Fallback scan that walks every record header directly."""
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


def scan_plugin_references(
    path: Path,
    pattern: bytes,
    signature_filter: bytes | None = None,
    bounds_path: Path | None = None,
) -> tuple[list[dict], int, str | None]:
    """Return (hits, records_scanned, error).

    Each hit is {"rawFormId": int, "signature": str, "compressed": bool}.
    When bounds_path is set, cached record bounds are used for a whole-file
    search and mapped back to records with bisect. Missing or stale bounds are
    built lazily. Compressed records are decompressed with zlib first. Without
    usable bounds, the fallback walks every record header directly.
    """
    if bounds_path is not None:
        try:
            bounds = ensure_bounds(path, bounds_path)
            result = _scan_with_bounds(path, pattern, signature_filter, bounds)
            if result is not None:
                return result
        except (BoundsError, OSError, ValueError, struct.error):
            pass
    return _scan_plugin_walk(path, pattern, signature_filter)
