"""Dialogue topic search and response info.

Dialogue topics are DIAL records. Each response is an INFO record stored in a
nested INFO group whose label is the parent DIAL FormID. This module reads
DIAL and INFO subrecords directly with bethkit, derives parent topic links
from the plugin group skeleton, and caches the compact active dialogue view in
memory until a plugin or the load order changes.

Public reusable API:
    search_dialogues(engine, query, plugin=None, limit=25)
    dialogue_info(engine, query, plugin=None)

Both functions take an configured Engine and return JSON-friendly dictionaries.
"""

from __future__ import annotations

import hashlib
import json
import struct
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

import bethkit as bk

from .assets import AssetError, read_asset
from .engine import Engine, EngineError
from .ids import hex24, hex32, origin_of_raw, parse_form_id, plugin_key
from .suggestions import closest_matches

DEFAULT_LIMIT = 25
MAX_LIMIT = 100
MAX_CACHED_SCANS = 4
MAX_WARNINGS = 20

_INDEX_CACHE: "OrderedDict[tuple[str, str], dict[str, Any]]" = OrderedDict()
_INDEX_CACHE_LOCK = threading.Lock()

EMOTION_NAMES: dict[int, str] = {
    0: "Neutral",
    1: "Anger",
    2: "Disgust",
    3: "Fear",
    4: "Sad",
    5: "Happy",
    6: "Surprise",
    7: "Puzzled",
}

TOPIC_CATEGORY_NAMES: dict[int, str] = {
    0: "Topic",
    1: "Favor",
    2: "Scene",
    3: "Combat",
    5: "Detection",
    6: "Service",
    7: "Miscellaneous",
}

TOPIC_FLAG_BITS: tuple[tuple[int, str], ...] = (
    (1, "Do All Before Repeating"),
)

RESPONSE_FLAG_BITS: tuple[tuple[int, str], ...] = (
    (1, "Goodbye"),
    (2, "Random"),
    (4, "Say once"),
    (8, "Requires Player Activation"),
    (16, "Info Refusal"),
    (32, "Random end"),
    (64, "Invisible continue"),
    (128, "Walk Away"),
    (256, "Walk Away Invisible in Menu"),
    (512, "Force subtitle"),
    (1024, "Can Move While Greeting"),
    (2048, "No Lip File"),
    (4096, "Requires Post Processing"),
    (8192, "Audio Output Override"),
    (16384, "Spends Favor Points"),
)

LINE_FLAG_BITS: tuple[tuple[int, str], ...] = (
    (1, "Use Emotion Animation"),
)

FAVOR_LEVEL_NAMES: dict[int, str] = {
    0: "None",
    1: "Small",
    2: "Medium",
    3: "Large",
}

RUN_ON_NAMES: dict[int, str] = {
    0: "Subject",
    1: "Target",
    2: "Reference",
    3: "Combat Target",
    4: "Linked Reference",
    5: "Quest Alias",
    6: "Package Data",
    7: "Event Data",
}

CONDITION_OPERATOR_NAMES: dict[int, str] = {
    0: "==",
    1: "!=",
    2: ">",
    3: ">=",
    4: "<",
    5: "<=",
}


def _round_float(value: float) -> float | str:
    if value != value or value in (float("inf"), float("-inf")):
        return str(value)
    return round(value, 6)


def _flag_names(value: int, bits: tuple[tuple[int, str], ...]) -> list[str]:
    return [name for bit, name in bits if value & bit]


def _decode_plain(raw: bytes) -> str | None:
    data = raw.split(b"\x00", 1)[0]
    if not data:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("cp1252", "replace")
    text = text.strip()
    return text or None


class _DialogueStringResolver:
    """Resolve localized DIAL/INFO strings from loose files or archives."""

    def __init__(
        self,
        engine: Engine,
        plugin_name: str,
        masters: list[str],
    ) -> None:
        stems: list[str] = []
        for name in [plugin_name, *masters]:
            stem = Path(str(name)).stem.lower()
            if stem and stem not in stems:
                stems.append(stem)
        self.engine = engine
        self._stems = stems
        self._loaded: set[str] = set()
        self._tables: list[Any] = []

    def _load(self, stem: str) -> None:
        if stem in self._loaded:
            return
        self._loaded.add(stem)
        data_dir = Path(self.engine.cfg.data_dir or "")
        conn = self.engine._db().conn
        files = (
            ("strings", bk.StringFileKind.STRINGS),
            ("ilstrings", bk.StringFileKind.IL_STRINGS),
            ("dlstrings", bk.StringFileKind.DL_STRINGS),
        )
        for suffix, kind in files:
            path = f"strings/{stem}_english.{suffix}"
            try:
                data, _source, _resolved, _requested = read_asset(
                    data_dir,
                    conn,
                    path,
                    alias_meshes=False,
                )
            except (AssetError, OSError):
                continue
            try:
                self._tables.append(bk.StringTable.from_bytes(data, kind))
            except Exception:
                continue

    def resolve(self, string_id: int) -> str | None:
        for stem in self._stems:
            self._load(stem)
        for table in self._tables:
            try:
                value = table.get(string_id)
            except Exception:
                continue
            if value is None:
                continue
            if isinstance(value, (bytes, bytearray)):
                raw = bytes(value)
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    text = raw.decode("cp1252", "replace")
                return text.rstrip("\x00")
            return str(value)
        return None

    def close(self) -> None:
        while self._tables:
            table = self._tables.pop()
            try:
                table.close()
            except Exception:
                pass


_LOCALIZED_HINT_KINDS: dict[str, str] = {
    "EDID": "strings",
    "FULL": "strings",
    "RNAM": "strings",
    "NAM1": "ilstrings",
}


def _decode_text(
    raw: bytes,
    *,
    localized: bool = False,
    resolver: _DialogueStringResolver | None = None,
    kind: str = "strings",
) -> tuple[str | None, int | None]:
    """Return decoded text and an optional localized string id."""
    if localized and len(raw) == 4:
        string_id = struct.unpack_from("<I", raw, 0)[0]
        resolved = resolver.resolve(string_id) if resolver is not None else None
        if resolved is not None:
            return resolved, string_id
        return f"<string 0x{string_id:08X}>", string_id
    if localized and len(raw) > 4:
        text = _decode_plain(raw)
        if text is not None:
            return text, None
    return _decode_plain(raw), None


def parse_dialogue_topic_fields(
    subrecords: list[tuple[str, bytes]],
    *,
    localized: bool = False,
    resolver: _DialogueStringResolver | None = None,
) -> dict[str, Any]:
    """Parse compact DIAL fields from ordered (signature, payload) pairs."""
    out: dict[str, Any] = {
        "editorId": None,
        "name": None,
        "priority": None,
        "branchRaw": None,
        "questRaw": None,
        "topicFlags": 0,
        "categoryValue": None,
        "subtypeValue": None,
        "subtypeName": None,
        "infoCount": None,
    }
    for sig, raw in subrecords:
        if sig == "EDID":
            out["editorId"] = _decode_plain(raw)
        elif sig == "FULL":
            text, _sid = _decode_text(
                raw,
                localized=localized,
                resolver=resolver,
                kind=_LOCALIZED_HINT_KINDS[sig],
            )
            out["name"] = text
        elif sig == "PNAM" and len(raw) >= 4:
            out["priority"] = _round_float(struct.unpack_from("<f", raw, 0)[0])
        elif sig == "BNAM" and len(raw) >= 4:
            out["branchRaw"] = struct.unpack_from("<I", raw, 0)[0]
        elif sig == "QNAM" and len(raw) >= 4:
            out["questRaw"] = struct.unpack_from("<I", raw, 0)[0]
        elif sig == "DATA" and raw:
            out["topicFlags"] = raw[0]
            if len(raw) >= 2:
                out["categoryValue"] = raw[1]
            if len(raw) >= 4:
                out["subtypeValue"] = struct.unpack_from("<H", raw, 2)[0]
        elif sig == "SNAM":
            out["subtypeName"] = _decode_plain(raw)
        elif sig == "TIFC" and len(raw) >= 4:
            out["infoCount"] = struct.unpack_from("<I", raw, 0)[0]
    return out


def parse_dialogue_condition(raw: bytes) -> dict[str, Any]:
    """Parse one 32-byte CTDA payload into compact JSON-friendly fields."""
    if len(raw) < 32:
        return {"raw": raw.hex()}
    type_byte = raw[0]
    comparison_float = struct.unpack_from("<f", raw, 4)[0]
    function = struct.unpack_from("<H", raw, 8)[0]
    param1 = struct.unpack_from("<i", raw, 12)[0]
    param2 = struct.unpack_from("<i", raw, 16)[0]
    run_on = struct.unpack_from("<I", raw, 20)[0]
    reference_raw = struct.unpack_from("<I", raw, 24)[0]
    param3 = struct.unpack_from("<i", raw, 28)[0]
    return {
        "operator": CONDITION_OPERATOR_NAMES.get(type_byte & 0x07, str(type_byte)),
        "operatorRaw": type_byte,
        "comparisonValue": _round_float(comparison_float),
        "functionIndex": function,
        "parameter1": param1,
        "parameter2": param2,
        "parameter3": param3,
        "runOn": RUN_ON_NAMES.get(run_on, str(run_on)),
        "referenceRaw": (
            reference_raw if reference_raw not in (0, 0xFFFFFFFF) else None
        ),
    }


def _new_response_line(index: int) -> dict[str, Any]:
    return {
        "index": index,
        "responseNumber": None,
        "responseText": None,
        "emotion": None,
        "emotionType": None,
        "emotionValue": None,
        "soundRaw": None,
        "flagsRaw": 0,
        "scriptNotes": None,
        "edits": None,
    }


def parse_dialogue_response_fields(
    subrecords: list[tuple[str, bytes]],
    *,
    localized: bool = False,
    resolver: _DialogueStringResolver | None = None,
) -> dict[str, Any]:
    """Parse compact INFO response fields, lines, and conditions."""
    out: dict[str, Any] = {
        "editorId": None,
        "responseText": None,
        "lines": [],
        "conditions": [],
        "responseFlagsRaw": 0,
        "resetHours": 0,
        "favorLevelValue": None,
        "speakerRaw": None,
        "prompt": None,
        "promptStringId": None,
        "previousInfoRaw": None,
        "walkAwayTopicRaw": None,
        "audioOutputOverrideRaw": None,
    }
    current: dict[str, Any] | None = None

    def ensure_line() -> dict[str, Any]:
        nonlocal current
        if current is None:
            current = _new_response_line(len(out["lines"]))
            out["lines"].append(current)
        return current

    for sig, raw in subrecords:
        if sig == "EDID":
            out["editorId"] = _decode_plain(raw)
        elif sig == "ENAM" and len(raw) >= 2:
            out["responseFlagsRaw"] = struct.unpack_from("<H", raw, 0)[0]
            if len(raw) >= 4:
                out["resetHours"] = struct.unpack_from("<H", raw, 2)[0]
        elif sig == "CNAM" and raw:
            out["favorLevelValue"] = raw[0]
        elif sig == "TRDT":
            current = _new_response_line(len(out["lines"]))
            out["lines"].append(current)
            if len(raw) >= 24:
                emotion_type, emotion_value = struct.unpack_from("<II", raw, 0)
                current["emotionType"] = int(emotion_type)
                current["emotion"] = EMOTION_NAMES.get(
                    int(emotion_type), str(emotion_type)
                )
                current["emotionValue"] = int(emotion_value)
                current["responseNumber"] = int(raw[12])
                sound_raw = struct.unpack_from("<I", raw, 16)[0]
                current["soundRaw"] = sound_raw or None
                current["flagsRaw"] = int(raw[20])
        elif sig == "NAM1":
            line = ensure_line()
            text, sid = _decode_text(
                raw,
                localized=localized,
                resolver=resolver,
                kind=_LOCALIZED_HINT_KINDS[sig],
            )
            line["responseText"] = text
            if sid is not None:
                line["textStringId"] = hex32(sid)
        elif sig == "NAM2":
            line = ensure_line()
            line["scriptNotes"] = _decode_plain(raw)
        elif sig == "NAM3":
            line = ensure_line()
            line["edits"] = _decode_plain(raw)
        elif sig == "CTDA":
            out["conditions"].append(parse_dialogue_condition(raw))
        elif sig == "ANAM" and len(raw) >= 4:
            out["speakerRaw"] = struct.unpack_from("<I", raw, 0)[0] or None
        elif sig == "RNAM":
            text, sid = _decode_text(
                raw,
                localized=localized,
                resolver=resolver,
                kind=_LOCALIZED_HINT_KINDS[sig],
            )
            out["prompt"] = text
            if sid is not None:
                out["promptStringId"] = hex32(sid)
        elif sig == "DNAM" and len(raw) >= 4:
            out["previousInfoRaw"] = struct.unpack_from("<I", raw, 0)[0] or None
        elif sig == "TWAT" and len(raw) >= 4:
            out["walkAwayTopicRaw"] = struct.unpack_from("<I", raw, 0)[0] or None
        elif sig == "ONAM" and len(raw) >= 4:
            out["audioOutputOverrideRaw"] = (
                struct.unpack_from("<I", raw, 0)[0] or None
            )
    texts = [
        str(line["responseText"])
        for line in out["lines"]
        if line.get("responseText") is not None
    ]
    out["responseText"] = "\n".join(texts) if texts else None
    return out


def _read_record_subrecords(
    data: bytes, payload_start: int, record_end: int
) -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    pos = payload_start
    while pos + 6 <= record_end:
        sig_text = data[pos : pos + 4].decode("ascii", "replace")
        size = struct.unpack_from("<H", data, pos + 4)[0]
        start = pos + 6
        end = start + size
        if end > record_end:
            break
        out.append((sig_text, data[start:end]))
        pos = end
    return out


def _scan_dialogue_file(
    path: Path, wanted_raw_ids: set[int]
) -> dict[str, Any]:
    """Scan a plugin for DIAL/INFO structure and requested record payloads.

    Skyrim stores INFO children in nested groups whose label is the parent DIAL
    FormID. This compact header scan records INFO -> parent DIAL raw FormIDs,
    response order per group, the TES4 localized flag, and raw subrecords for
    only the requested winning dialogue records. Other top-level groups are
    skipped by size, so large worldspace and cell groups are never walked.
    """
    parents: dict[int, int] = {}
    orders: dict[int, int] = {}
    order_counts: dict[int, int] = {}
    records: dict[int, tuple[bytes, list[tuple[str, bytes]]]] = {}
    localized = False
    try:
        data = path.read_bytes()
    except OSError:
        return {
            "parents": parents,
            "orders": orders,
            "records": records,
            "localized": localized,
        }
    length = len(data)

    def scan_group(offset: int, end: int, current_parent: int | None) -> None:
        while offset + 24 <= end:
            sig = data[offset : offset + 4]
            if sig == b"GRUP":
                size = struct.unpack_from("<I", data, offset + 4)[0]
                if size < 24:
                    return
                next_offset = offset + size
                if next_offset > end:
                    next_offset = end
                label = data[offset + 8 : offset + 12]
                group_type = struct.unpack_from("<i", data, offset + 12)[0]
                child_end = min(next_offset, end)
                if group_type == 7 and len(label) == 4:
                    parent_raw = struct.unpack_from("<I", label, 0)[0]
                    scan_group(offset + 24, child_end, parent_raw)
                else:
                    scan_group(offset + 24, child_end, current_parent)
                offset = next_offset
            else:
                payload_size = struct.unpack_from("<I", data, offset + 4)[0]
                form_id = struct.unpack_from("<I", data, offset + 12)[0]
                record_end = min(offset + 24 + payload_size, end)
                if sig == b"INFO" and current_parent is not None:
                    parents[form_id] = current_parent
                    order = order_counts.get(current_parent, 0)
                    order_counts[current_parent] = order + 1
                    orders[form_id] = order
                if form_id in wanted_raw_ids:
                    subrecords = _read_record_subrecords(
                        data, offset + 24, record_end
                    )
                    records[form_id] = (sig, subrecords)
                offset += 24 + payload_size

    offset = 0
    while offset + 24 <= length:
        sig = data[offset : offset + 4]
        if sig == b"GRUP":
            size = struct.unpack_from("<I", data, offset + 4)[0]
            if size < 24:
                break
            next_offset = offset + size
            if next_offset > length:
                next_offset = length
            label = data[offset + 8 : offset + 12]
            if label == b"DIAL":
                scan_group(offset + 24, next_offset, None)
            offset = next_offset
        else:
            if sig == b"TES4":
                flags = struct.unpack_from("<I", data, offset + 8)[0]
                localized = bool(flags & 0x1)
            payload_size = struct.unpack_from("<I", data, offset + 4)[0]
            offset += 24 + payload_size
    return {
        "parents": parents,
        "orders": orders,
        "records": records,
        "localized": localized,
    }


def _plugin_stamp(plugin_rows: list[dict]) -> str:
    source = json.dumps(
        [
            (
                row["name"],
                int(row["size"]),
                int(row["mtime_ns"]),
                int(row["load_index"]),
                row["masters"],
                str(row["path"]),
            )
            for row in plugin_rows
        ],
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha1(source.encode("utf-8")).hexdigest()[:16]


def _cache_get(key: tuple[str, str]) -> dict[str, Any] | None:
    with _INDEX_CACHE_LOCK:
        value = _INDEX_CACHE.get(key)
        if value is not None:
            _INDEX_CACHE.move_to_end(key)
        return value


def _cache_put(key: tuple[str, str], value: dict[str, Any]) -> None:
    with _INDEX_CACHE_LOCK:
        _INDEX_CACHE[key] = value
        _INDEX_CACHE.move_to_end(key)
        while len(_INDEX_CACHE) > MAX_CACHED_SCANS:
            _INDEX_CACHE.popitem(last=False)


def _winner_dialogue_rows(conn: Any) -> list[Any]:
    return conn.execute(
        "SELECT * FROM ("
        " SELECT r.plugin AS plugin, r.raw_form_id AS raw_form_id, "
        "r.origin AS origin, r.object_id AS object_id, "
        "r.signature AS signature, r.editor_id AS editor_id, "
        "p.display_name AS plugin_display, p.load_index AS load_index, "
        "ROW_NUMBER() OVER ("
        "PARTITION BY r.origin, r.object_id ORDER BY p.load_index DESC"
        ") AS rn "
        "FROM records r JOIN plugins p ON p.name = r.plugin "
        "WHERE p.load_index >= 0 AND r.signature IN ('DIAL', 'INFO')"
        ") WHERE rn = 1"
    ).fetchall()


def _build_dialogue_index(engine: Engine, plugin_rows: list[dict]) -> dict[str, Any]:
    conn = engine._db().conn
    display_by_key = {
        str(row["name"]): str(row["display_name"]) for row in plugin_rows
    }
    winners = [dict(row) for row in _winner_dialogue_rows(conn)]
    by_plugin: dict[str, list[dict[str, Any]]] = {}
    for row in winners:
        by_plugin.setdefault(str(row["plugin"]), []).append(row)

    topics: dict[tuple[str, int], dict[str, Any]] = {}
    responses: dict[tuple[str, int], dict[str, Any]] = {}
    warnings: list[str] = []

    for prow in plugin_rows:
        if len(warnings) >= MAX_WARNINGS:
            break
        pname = str(prow["name"])
        plugin_winners = by_plugin.get(pname)
        if not plugin_winners:
            continue
        display = str(prow["display_name"])
        load_index = int(prow["load_index"])
        try:
            masters_raw = json.loads(prow["masters"] or "[]")
            masters = [str(master) for master in masters_raw]
        except (TypeError, ValueError):
            masters = []
        wanted = {int(row["raw_form_id"]): row for row in plugin_winners}
        try:
            structure = _scan_dialogue_file(Path(str(prow["path"])), set(wanted))
        except Exception as exc:
            warnings.append(f"{display}: {exc}")
            continue
        parents = structure["parents"]
        orders = structure["orders"]
        record_payloads = structure["records"]
        localized = bool(structure["localized"])
        resolver = (
            _DialogueStringResolver(engine, pname, masters) if localized else None
        )
        try:
            for raw_form_id, row in wanted.items():
                record_data = record_payloads.get(raw_form_id)
                if record_data is None:
                    continue
                record_sig, subrecords = record_data
                signature = str(row["signature"])
                if record_sig and record_sig != signature.encode("ascii", "ignore"):
                    signature = record_sig.decode("ascii", "replace")
                origin = str(row["origin"])
                object_id = int(row["object_id"])
                key = (origin, object_id)
                if signature == "DIAL":
                    parsed = parse_dialogue_topic_fields(
                        subrecords, localized=localized, resolver=resolver
                    )
                    editor_id = parsed.get("editorId") or row.get("editor_id")
                    topics[key] = {
                        "key": key,
                        "origin": origin,
                        "object_id": object_id,
                        "raw_form_id": raw_form_id,
                        "plugin": pname,
                        "pluginDisplay": display,
                        "loadIndex": load_index,
                        "definitionPlugin": display_by_key.get(origin, origin),
                        "editorId": editor_id,
                        "name": parsed["name"],
                        "priority": parsed["priority"],
                        "branchRaw": parsed["branchRaw"],
                        "questRaw": parsed["questRaw"],
                        "topicFlags": parsed["topicFlags"],
                        "categoryValue": parsed["categoryValue"],
                        "subtypeValue": parsed["subtypeValue"],
                        "subtypeName": parsed["subtypeName"],
                        "infoCount": parsed["infoCount"],
                        "responses": [],
                    }
                else:
                    parsed = parse_dialogue_response_fields(
                        subrecords, localized=localized, resolver=resolver
                    )
                    editor_id = parsed.get("editorId") or row.get("editor_id")
                    parent_raw = parents.get(raw_form_id)
                    topic_key: tuple[str, int] | None = None
                    if parent_raw is not None:
                        parent_origin, parent_object = origin_of_raw(
                            parent_raw, masters, pname
                        )
                        topic_key = (parent_origin, parent_object)
                    responses[key] = {
                        "key": key,
                        "origin": origin,
                        "object_id": object_id,
                        "raw_form_id": raw_form_id,
                        "plugin": pname,
                        "pluginDisplay": display,
                        "loadIndex": load_index,
                        "definitionPlugin": display_by_key.get(origin, origin),
                        "editorId": editor_id,
                        "topicKey": topic_key,
                        "groupOrder": int(orders.get(raw_form_id, object_id)),
                        "responseText": parsed["responseText"],
                        "lines": parsed["lines"],
                        "conditions": parsed["conditions"],
                        "responseFlagsRaw": parsed["responseFlagsRaw"],
                        "resetHours": parsed["resetHours"],
                        "favorLevelValue": parsed["favorLevelValue"],
                        "speakerRaw": parsed["speakerRaw"],
                        "prompt": parsed["prompt"],
                        "promptStringId": parsed["promptStringId"],
                        "previousInfoRaw": parsed["previousInfoRaw"],
                        "walkAwayTopicRaw": parsed["walkAwayTopicRaw"],
                        "audioOutputOverrideRaw": parsed[
                            "audioOutputOverrideRaw"
                        ],
                    }
            missing = sorted(set(wanted) - set(record_payloads))
            if missing and len(warnings) < MAX_WARNINGS:
                warnings.append(
                    f"{display}: {len(missing)} dialogue record(s) were not found"
                )
        finally:
            if resolver is not None:
                resolver.close()

    for response in responses.values():
        topic_key = response.get("topicKey")
        if topic_key is not None:
            topic = topics.get(topic_key)
            if topic is not None:
                topic["responses"].append(response["key"])
    for topic in topics.values():
        topic["responses"].sort(
            key=lambda key: (
                int(responses[key]["loadIndex"]),
                int(responses[key]["groupOrder"]),
                int(responses[key]["object_id"]),
            )
        )
    return {"topics": topics, "responses": responses, "warnings": warnings}


def _get_dialogue_index(engine: Engine) -> dict[str, Any]:
    conn = engine._db().conn
    plugin_rows = [
        dict(row) for row in conn.execute("SELECT * FROM plugins ORDER BY load_index")
    ]
    if not plugin_rows:
        raise EngineError(
            "The plugin index is empty. Call skyrim_status to check indexing."
        )
    data_dir = str(engine.cfg.data_dir or "").lower()
    cache_key = (data_dir, _plugin_stamp(plugin_rows))
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    index = _build_dialogue_index(engine, plugin_rows)
    _cache_put(cache_key, index)
    return index


def _resolve_raw_target(
    engine: Engine,
    rows: dict[str, dict],
    plugin_name: str,
    raw_form_id: int | None,
) -> dict[str, Any] | None:
    if raw_form_id in (None, 0, 0xFFFFFFFF):
        return None
    plugin_row = rows.get(plugin_name)
    try:
        masters = [
            str(master)
            for master in json.loads((plugin_row or {}).get("masters") or "[]")
        ]
    except (TypeError, ValueError):
        masters = []
    origin, object_id = origin_of_raw(int(raw_form_id), masters, plugin_name)
    origin_row = rows.get(origin)
    source_plugin = (
        str(origin_row["display_name"]) if origin_row is not None else origin
    )
    out: dict[str, Any] = {
        "formId": engine._format_refid(origin, object_id, rows),
        "objectId": hex24(object_id),
        "sourcePlugin": source_plugin,
    }
    winner = engine._winner(origin, object_id)
    if winner is None:
        out["resolved"] = False
        return out
    out["signature"] = str(winner["signature"])
    out["editorId"] = winner["editor_id"]
    winning = str(winner["plugin_display"])
    if winning.lower() != source_plugin.lower():
        out["winningPlugin"] = winning
    return out


def _topic_identity(
    engine: Engine,
    topic: dict[str, Any],
    rows: dict[str, dict],
    *,
    include_source: bool = False,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "refId": engine._format_refid(
            str(topic["origin"]), int(topic["object_id"]), rows
        ),
        "objectId": hex24(int(topic["object_id"])),
        "signature": "DIAL",
        "editorId": topic.get("editorId"),
        "name": topic.get("name"),
        "definitionPlugin": topic.get("definitionPlugin"),
        "winningPlugin": topic.get("pluginDisplay"),
    }
    if include_source:
        out["sourcePlugin"] = topic.get("pluginDisplay")
    return out


def _response_identity(
    engine: Engine,
    response: dict[str, Any],
    rows: dict[str, dict],
    *,
    include_source: bool = False,
    include_text: bool = False,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "refId": engine._format_refid(
            str(response["origin"]), int(response["object_id"]), rows
        ),
        "objectId": hex24(int(response["object_id"])),
        "signature": "INFO",
        "editorId": response.get("editorId"),
        "definitionPlugin": response.get("definitionPlugin"),
        "winningPlugin": response.get("pluginDisplay"),
    }
    if include_source:
        out["sourcePlugin"] = response.get("pluginDisplay")
    if include_text:
        out["responseText"] = response.get("responseText")
    return out


def _plugin_matches(
    entry: dict[str, Any], plugin_filter: str | None
) -> bool:
    if not plugin_filter:
        return True
    return (
        str(entry.get("plugin", "")).lower() == plugin_filter
        or str(entry.get("origin", "")).lower() == plugin_filter
    )


def _validate_plugin_filter(
    engine: Engine, plugin: str | None
) -> str | None:
    if plugin is None or not str(plugin).strip():
        return None
    key = plugin_key(plugin)
    rows = engine._plugin_rows()
    if key not in rows:
        names = [str(row["display_name"]) for row in rows.values()]
        raise EngineError(
            f"Plugin '{plugin}' is not in the active load order.",
            suggestions=closest_matches(str(plugin), names, 5),
        )
    return key


def _find_exact_editor(
    engine: Engine,
    index: dict[str, Any],
    text: str,
    plugin_filter: str | None,
) -> tuple[str, dict[str, Any]] | None:
    needle = text.casefold()
    topic_matches = [
        topic
        for topic in index["topics"].values()
        if str(topic.get("editorId") or "").casefold() == needle
        and _plugin_matches(topic, plugin_filter)
    ]
    if topic_matches:
        topic_matches.sort(
            key=lambda item: (
                -int(item["loadIndex"]),
                str(item.get("pluginDisplay") or "").lower(),
                int(item["object_id"]),
            )
        )
        return "topic", topic_matches[0]
    response_matches = [
        response
        for response in index["responses"].values()
        if str(response.get("editorId") or "").casefold() == needle
        and _plugin_matches(response, plugin_filter)
    ]
    if response_matches:
        response_matches.sort(
            key=lambda item: (
                -int(item["loadIndex"]),
                str(item.get("pluginDisplay") or "").lower(),
                int(item["object_id"]),
            )
        )
        return "response", response_matches[0]
    return None


def _is_explicit_formid_query(text: str) -> bool:
    lowered = text.lower()
    if lowered.startswith("formid:") or lowered.startswith("0x"):
        return True
    if ":" in text and not lowered.startswith("formid:"):
        right = text.split(":", 1)[1].strip()
        return parse_form_id(right) is not None
    return False


def _resolve_formid_target(
    engine: Engine,
    index: dict[str, Any],
    query: Any,
    plugin: str | None,
) -> tuple[str, dict[str, Any]] | None:
    text = str(query).strip()
    if not (
        _is_explicit_formid_query(text)
        or parse_form_id(query) is not None
    ):
        return None
    ident = engine._resolve_vmad_identity(query, plugin)
    record = ident["record"]
    signature = str(record["signature"])
    key = (str(record["origin"]), int(record["object_id"]))
    if signature == "DIAL":
        topic = index["topics"].get(key)
        if topic is None:
            raise EngineError(
                f"Record {hex32(int(record['raw_form_id']))} is a DIAL topic, "
                "but it is not present in the active dialogue index."
            )
        return "topic", topic
    if signature == "INFO":
        response = index["responses"].get(key)
        if response is None:
            raise EngineError(
                f"Record {hex32(int(record['raw_form_id']))} is an INFO response, "
                "but it is not present in the active dialogue index."
            )
        return "response", response
    refid = engine._format_refid(
        str(record["origin"]), int(record["object_id"]), engine._plugin_rows()
    )
    raise EngineError(
        f"Record {refid} has signature {signature}. Dialogue lookup accepts only "
        "DIAL topics and INFO responses."
    )


def _response_result(
    engine: Engine,
    response: dict[str, Any],
    rows: dict[str, dict],
) -> dict[str, Any]:
    return _response_identity(
        engine,
        response,
        rows,
        include_source=True,
        include_text=True,
    )


def _topic_result(
    engine: Engine,
    topic: dict[str, Any],
    response_keys: list[tuple[str, int]],
    responses: dict[tuple[str, int], dict[str, Any]],
    rows: dict[str, dict],
    *,
    topic_matched: bool = False,
) -> dict[str, Any]:
    response_items: list[dict[str, Any]] = []
    for key in response_keys:
        response = responses.get(key)
        if response is not None:
            response_items.append(_response_result(engine, response, rows))
    out: dict[str, Any] = {
        "topic": _topic_identity(engine, topic, rows, include_source=True),
        "topicMatched": topic_matched,
        "responseCount": len(response_items),
        "responses": response_items,
    }
    return out


def _dialogue_exact_result(
    engine: Engine,
    index: dict[str, Any],
    match: str,
    kind: str,
    entry: dict[str, Any],
    rows: dict[str, dict],
) -> dict[str, Any]:
    topics = index["topics"]
    responses = index["responses"]
    if kind == "topic":
        response_keys = list(entry.get("responses", []))
        result = _topic_result(
            engine,
            entry,
            response_keys,
            responses,
            rows,
            topic_matched=True,
        )
    else:
        topic_key = entry.get("topicKey")
        topic = topics.get(topic_key) if topic_key is not None else None
        if topic is None:
            response_items = [_response_result(engine, entry, rows)]
            result = {
                "topic": None,
                "topicMatched": False,
                "responseCount": 1,
                "responses": response_items,
            }
        else:
            result = _topic_result(
                engine,
                topic,
                [entry["key"]],
                responses,
                rows,
                topic_matched=False,
            )
    return {
        "ok": True,
        "query": "",
        "match": match,
        "matched": kind,
        "count": 1,
        "totalMatched": 1,
        "truncated": False,
        "results": [result],
    }


def _search_score(
    topic: dict[str, Any],
    matched_responses: list[dict[str, Any]],
    needle: str,
) -> int:
    editor = str(topic.get("editorId") or "").lower()
    name = str(topic.get("name") or "").lower()
    if editor and editor == needle:
        return 0
    if any(
        str(item.get("editorId") or "").lower() == needle
        for item in matched_responses
    ):
        return 1
    if editor.startswith(needle):
        return 2
    if needle in editor:
        return 3
    if name == needle:
        return 4
    if needle in name:
        return 5
    if any(
        str(item.get("editorId") or "").lower().startswith(needle)
        for item in matched_responses
    ):
        return 6
    return 7


def search_dialogues(
    engine: Engine,
    query: str,
    plugin: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Search active DIAL topics and INFO responses by text, EditorID, or FormID.

    Text matching is case-insensitive across topic EditorIDs, topic names,
    response EditorIDs, and response text. A topic or response FormID, or an
    exact EditorID, returns that record directly. Results group responses under
    each topic and report the winning plugin for the topic and each response.
    """
    query_text = str(query).strip() if query is not None else ""
    if not query_text:
        raise EngineError(
            "Provide query text, an exact dialogue EditorID, or a topic or "
            "response FormID."
        )
    with engine.lock:
        engine._require_configured()
        plugin_filter = _validate_plugin_filter(engine, plugin)
        index = _get_dialogue_index(engine)
        rows = engine._plugin_rows()

        target: tuple[str, dict[str, Any]] | None = None
        match_kind = "text"
        if not _is_explicit_formid_query(query_text):
            target = _find_exact_editor(engine, index, query_text, plugin_filter)
            if target is not None:
                match_kind = "editorid"
        if target is None:
            formid_target = _resolve_formid_target(
                engine, index, query_text, plugin
            )
            if formid_target is not None:
                target = formid_target
                match_kind = "formid"
        if target is not None:
            kind, entry = target
            out = _dialogue_exact_result(
                engine, index, match_kind, kind, entry, rows
            )
            out["query"] = query_text
            if plugin_filter is not None and not _plugin_matches(
                entry, plugin_filter
            ):
                out.update(
                    {
                        "count": 0,
                        "totalMatched": 0,
                        "results": [],
                        "truncated": False,
                        "hint": "The matched record is outside the requested plugin.",
                    }
                )
            return out

        needle = query_text.casefold()
        topics = index["topics"]
        responses = index["responses"]
        candidate_results: list[tuple[tuple[int, str, str, int], dict[str, Any]]] = []
        total_matched = 0
        for topic in topics.values():
            if not _plugin_matches(topic, plugin_filter):
                continue
            topic_editor = str(topic.get("editorId") or "").casefold()
            topic_name = str(topic.get("name") or "").casefold()
            topic_matched = (
                bool(needle)
                and (needle in topic_editor or needle in topic_name)
            )
            matched_response_keys: list[tuple[str, int]] = []
            matched_response_objects: list[dict[str, Any]] = []
            for key in topic.get("responses", []):
                response = responses.get(key)
                if response is None:
                    continue
                response_editor = str(response.get("editorId") or "").casefold()
                texts = [
                    str(line.get("responseText") or "").casefold()
                    for line in response.get("lines", [])
                ]
                response_matched = bool(needle) and (
                    needle in response_editor
                    or any(needle in text for text in texts)
                )
                if response_matched:
                    matched_response_keys.append(key)
                    matched_response_objects.append(response)
            if not topic_matched and not matched_response_keys:
                continue
            total_matched += 1
            response_keys = (
                list(topic.get("responses", []))
                if topic_matched
                else matched_response_keys
            )
            result = _topic_result(
                engine,
                topic,
                response_keys,
                responses,
                rows,
                topic_matched=topic_matched,
            )
            score = _search_score(topic, matched_response_objects, needle)
            sort_key = (
                score,
                str(topic.get("editorId") or "").lower(),
                str(topic.get("pluginDisplay") or "").lower(),
                int(topic["object_id"]),
            )
            candidate_results.append((sort_key, result))

        candidate_results.sort(key=lambda pair: pair[0])
        cap = max(1, min(int(limit), MAX_LIMIT))
        selected = [result for _key, result in candidate_results[:cap]]
        out: dict[str, Any] = {
            "ok": True,
            "query": query_text,
            "match": "text",
            "count": len(selected),
            "totalMatched": total_matched,
            "truncated": total_matched > len(selected),
            "results": selected,
        }
        if not selected:
            editor_ids: list[str] = []
            for topic in topics.values():
                editor = topic.get("editorId")
                if editor:
                    editor_ids.append(str(editor))
            for response in responses.values():
                editor = response.get("editorId")
                if editor:
                    editor_ids.append(str(editor))
            suggestions = closest_matches(query_text, editor_ids, 5)
            if suggestions:
                out["suggestions"] = suggestions
            out["hint"] = (
                "No dialogue topic name, response text, EditorID, or FormID matched. "
                "Check the spelling or try another text fragment."
            )
        return out


def _voice_info(
    engine: Engine,
    response: dict[str, Any],
    quest_editor_id: str | None,
    topic_editor_id: str | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    conn = engine._db().conn
    plugin_display = str(response.get("pluginDisplay") or "").lower()
    topic_prefix = str(topic_editor_id or "")[:15].lower()
    quest_prefix = str(quest_editor_id or "")[:10].lower()
    object_hex = f"{int(response['object_id']):08x}"
    lines_out: list[dict[str, Any]] = []
    all_paths: list[str] = []
    for line in response.get("lines", []):
        number = line.get("responseNumber")
        if number is None:
            number = int(line.get("index", 0)) + 1
        filename = (
            f"{quest_prefix}_{topic_prefix}_{object_hex}_{int(number)}.fuz"
        )
        pattern = f"sound/voice/{plugin_display}/*/{filename}"
        escaped = filename.replace("\\", "\\\\").replace("%", "\\%").replace(
            "_", "\\_"
        )
        try:
            found = [
                str(row["path"])
                for row in conn.execute(
                    "SELECT DISTINCT path FROM entries WHERE path LIKE ? ESCAPE '\\' "
                    "ORDER BY path",
                    (f"sound/voice/%/{escaped}",),
                ).fetchall()
            ]
        except Exception:
            found = []
        for path in found:
            if path not in all_paths:
                all_paths.append(path)
        lines_out.append(
            {
                "index": int(line.get("index", 0)),
                "responseNumber": int(number),
                "responseText": line.get("responseText"),
                "emotion": line.get("emotion"),
                "emotionValue": line.get("emotionValue"),
                "flags": {
                    "raw": int(line.get("flagsRaw", 0)),
                    "flags": _flag_names(int(line.get("flagsRaw", 0)), LINE_FLAG_BITS),
                },
                "scriptNotes": line.get("scriptNotes"),
                "edits": line.get("edits"),
                "voicePattern": pattern,
                "voicePaths": found,
            }
        )
    return lines_out, all_paths


def _format_condition(
    engine: Engine,
    condition: dict[str, Any],
    rows: dict[str, dict],
    plugin_name: str,
) -> dict[str, Any]:
    out = {
        key: value
        for key, value in condition.items()
        if key != "referenceRaw"
    }
    reference_raw = condition.get("referenceRaw")
    out["reference"] = _resolve_raw_target(
        engine, rows, plugin_name, reference_raw
    )
    return out


def _format_topic_info(
    engine: Engine,
    topic: dict[str, Any],
    rows: dict[str, dict],
) -> dict[str, Any]:
    plugin_name = str(topic["plugin"])
    category_value = topic.get("categoryValue")
    out = _topic_identity(engine, topic, rows)
    out.update(
        {
            "priority": topic.get("priority"),
            "category": (
                TOPIC_CATEGORY_NAMES.get(int(category_value), category_value)
                if category_value is not None
                else None
            ),
            "subtype": topic.get("subtypeValue"),
            "subtypeName": topic.get("subtypeName"),
            "topicFlags": {
                "raw": int(topic.get("topicFlags", 0)),
                "flags": _flag_names(
                    int(topic.get("topicFlags", 0)), TOPIC_FLAG_BITS
                ),
            },
            "infoCount": topic.get("infoCount"),
            "quest": _resolve_raw_target(
                engine, rows, plugin_name, topic.get("questRaw")
            ),
            "branch": _resolve_raw_target(
                engine, rows, plugin_name, topic.get("branchRaw")
            ),
        }
    )
    return out


def _format_response_detail(
    engine: Engine,
    response: dict[str, Any],
    rows: dict[str, dict],
    topic: dict[str, Any] | None,
) -> dict[str, Any]:
    plugin_name = str(response["plugin"])
    plugin_display = str(response.get("pluginDisplay") or "unknown")
    quest_target = (
        _resolve_raw_target(engine, rows, str(topic["plugin"]), topic.get("questRaw"))
        if topic is not None
        else None
    )
    quest_editor_id = (
        str(quest_target.get("editorId"))
        if isinstance(quest_target, dict) and quest_target.get("editorId")
        else None
    )
    topic_editor_id = (
        str(topic.get("editorId")) if topic and topic.get("editorId") else None
    )
    lines_out, voice_paths = _voice_info(
        engine, response, quest_editor_id, topic_editor_id
    )
    refid = engine._format_refid(
        str(response["origin"]), int(response["object_id"]), rows
    )
    favor_value = response.get("favorLevelValue")
    out: dict[str, Any] = {
        "refId": refid,
        "objectId": hex24(int(response["object_id"])),
        "signature": "INFO",
        "editorId": response.get("editorId"),
        "definitionPlugin": response.get("definitionPlugin"),
        "winningPlugin": plugin_display,
        "loadIndex": int(response["loadIndex"]),
        "responseText": response.get("responseText"),
        "lines": lines_out,
        "responseFlags": {
            "raw": int(response.get("responseFlagsRaw", 0)),
            "flags": _flag_names(
                int(response.get("responseFlagsRaw", 0)), RESPONSE_FLAG_BITS
            ),
        },
        "resetHours": int(response.get("resetHours", 0)),
        "favorLevel": (
            FAVOR_LEVEL_NAMES.get(int(favor_value), favor_value)
            if favor_value is not None
            else None
        ),
        "prompt": response.get("prompt"),
        "speaker": _resolve_raw_target(
            engine, rows, plugin_name, response.get("speakerRaw")
        ),
        "conditions": [
            _format_condition(engine, condition, rows, plugin_name)
            for condition in response.get("conditions", [])
        ],
        "voicePaths": voice_paths,
    }
    try:
        vmad = engine.vmad(refid)
    except EngineError as exc:
        vmad = {"hasVmad": False, "scripts": [], "fragments": []}
        out["vmadError"] = str(exc)
    out["hasVmad"] = bool(vmad.get("hasVmad", False))
    out["scripts"] = list(vmad.get("scripts") or [])
    out["fragments"] = list(vmad.get("fragments") or [])
    out["responseFragments"] = list(vmad.get("responseFragments") or [])
    out["topicFragments"] = list(vmad.get("topicFragments") or [])
    if vmad.get("fragmentFile"):
        out["fragmentFile"] = vmad["fragmentFile"]
    return out


def dialogue_info(
    engine: Engine,
    query: str,
    plugin: str | None = None,
) -> dict[str, Any]:
    """Return one dialogue topic with ordered responses and full response data.

    Query accepts a topic EditorID, a response EditorID, or a topic or response
    FormID. Each response includes response text, lines, conditions, voice file
    paths, Papyrus scripts, and fragments. Voice paths are found in indexed
    archives by the Skyrim .fuz naming convention; voicePattern shows the
    expected relative path when a file is absent.
    """
    query_text = str(query).strip() if query is not None else ""
    if not query_text:
        raise EngineError(
            "Provide a dialogue topic EditorID, response EditorID, or FormID."
        )
    with engine.lock:
        engine._require_configured()
        plugin_filter = _validate_plugin_filter(engine, plugin)
        index = _get_dialogue_index(engine)
        rows = engine._plugin_rows()
        target: tuple[str, dict[str, Any]] | None = None
        match_kind = "editorid"
        if not _is_explicit_formid_query(query_text):
            target = _find_exact_editor(engine, index, query_text, plugin_filter)
        if target is None:
            formid_target = _resolve_formid_target(
                engine, index, query_text, plugin
            )
            if formid_target is not None:
                target = formid_target
                match_kind = "formid"
        if target is None:
            editor_ids: list[str] = []
            for topic in index["topics"].values():
                if topic.get("editorId"):
                    editor_ids.append(str(topic["editorId"]))
            for response in index["responses"].values():
                if response.get("editorId"):
                    editor_ids.append(str(response["editorId"]))
            suggestions = closest_matches(query_text, editor_ids, 5)
            raise EngineError(
                f"No dialogue topic or response matched '{query_text}'.",
                suggestions=suggestions,
            )

        kind, entry = target
        if plugin_filter is not None and not _plugin_matches(
            entry, plugin_filter
        ):
            raise EngineError(
                f"The dialogue record '{query_text}' is outside the requested plugin."
            )

        selected_response: dict[str, Any] | None = None
        topic: dict[str, Any] | None
        if kind == "topic":
            topic = entry
            response_keys = list(topic.get("responses", []))
        else:
            selected_response = entry
            topic_key = entry.get("topicKey")
            topic = (
                index["topics"].get(topic_key)
                if topic_key is not None
                else None
            )
            response_keys = (
                list(topic.get("responses", []))
                if topic is not None
                else [entry["key"]]
            )
        topic_out = (
            _format_topic_info(engine, topic, rows)
            if topic is not None
            else None
        )
        responses_out = [
            _format_response_detail(
                engine, index["responses"][key], rows, topic
            )
            for key in response_keys
            if key in index["responses"]
        ]
        out: dict[str, Any] = {
            "ok": True,
            "query": query_text,
            "match": match_kind,
            "matched": kind,
            "topic": topic_out,
            "responses": responses_out,
            "responseCount": len(responses_out),
        }
        if selected_response is not None:
            out["matchedResponse"] = _response_identity(
                engine,
                selected_response,
                rows,
                include_source=True,
                include_text=True,
            )
        if not responses_out:
            out["hint"] = (
                "This dialogue topic has no responses in the active load order."
            )
        if index.get("warnings"):
            out["warnings"] = list(index["warnings"])[:MAX_WARNINGS]
        return out
