from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import Any

_K4D_MAGIC = 0x3144344B  # "K4D1"
_HEADER_BYTES = 16
_MAX_MANIFEST_BYTES = 16 * 1024 * 1024


def _align16(n: int) -> int:
    return (n + 15) & ~15


def _summarize_k4d(path: Path, _storage: str) -> dict[str, Any]:
    try:
        file_size = path.stat().st_size
        with path.open("rb") as f:
            prefix = f.read(_HEADER_BYTES)
            if len(prefix) < _HEADER_BYTES:
                return {"kind": "k4d", "fields": {"error": "file too small"}}
            magic, v_maj, v_min, flags, mlen = struct.unpack("<IHHII", prefix)
            fields: dict[str, Any] = {
                "magic_hex": f"0x{magic:08x}",
                "version": f"{v_maj}.{v_min}",
                "header_json_bytes": mlen,
                "file_bytes": file_size,
            }
            if magic != _K4D_MAGIC:
                fields["error"] = f"unexpected magic 0x{magic:08x} (expected 0x{_K4D_MAGIC:08x})"
                return {"kind": "k4d", "fields": fields}
            if v_maj != 1:
                fields["error"] = f"unsupported major version {v_maj}"
                return {"kind": "k4d", "fields": fields}
            if flags != 0:
                fields["error"] = f"unsupported header flags 0x{flags:08x}"
                return {"kind": "k4d", "fields": fields}
            if mlen == 0 or mlen > _MAX_MANIFEST_BYTES or _HEADER_BYTES + mlen > file_size:
                fields["error"] = f"invalid or truncated manifest length {mlen}"
                return {"kind": "k4d", "fields": fields}
            raw = f.read(mlen)
            if len(raw) != mlen:
                fields["error"] = "truncated manifest"
                return {"kind": "k4d", "fields": fields}
    except OSError as exc:
        return {"kind": "k4d", "fields": {"error": f"read failed: {exc}"}}

    if raw.startswith(b"\xef\xbb\xbf"):
        fields["error"] = "manifest JSON must not contain a UTF-8 BOM"
        return {"kind": "k4d", "fields": fields}

    try:
        meta = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        fields["error"] = f"manifest JSON parse: {exc}"
        return {"kind": "k4d", "fields": fields}

    if not isinstance(meta, dict) or meta.get("format") != "k4d" or meta.get("schema_version") != 1:
        fields["error"] = "invalid k4d manifest root"
        return {"kind": "k4d", "fields": fields}

    req_ext = meta.get("required_extensions") or []
    if req_ext:
        fields["error"] = f"unsupported required_extensions: {req_ext}"
        return {"kind": "k4d", "fields": fields}

    data_offset = _align16(_HEADER_BYTES + mlen)
    fields["data_offset"] = data_offset
    if data_offset > file_size:
        fields["error"] = "truncated header alignment padding"
        return {"kind": "k4d", "fields": fields}

    chunks = meta.get("chunks")
    if not isinstance(chunks, list):
        fields["error"] = "invalid or missing chunks list"
        return {"kind": "k4d", "fields": fields}
    for idx, ch in enumerate(chunks):
        if not isinstance(ch, dict):
            fields["error"] = f"invalid chunk entry at index {idx}"
            return {"kind": "k4d", "fields": fields}
        off = ch.get("byte_offset")
        length = ch.get("byte_length")
        if (
            type(off) is not int
            or type(length) is not int
            or off < data_offset
            or off % 16 != 0
            or length < 0
            or _align16(off + length) > file_size
        ):
            fields["error"] = (
                f"chunk {idx} out of bounds or misaligned (offset={off}, len={length}, file={file_size})"
            )
            return {"kind": "k4d", "fields": fields}

    if isinstance(meta.get("gaussian_count"), int):
        fields["gaussian_count"] = meta["gaussian_count"]

    model = meta.get("model")
    if isinstance(model, dict):
        motion = model.get("motion")
        if isinstance(motion, dict):
            fields["motion_degree"] = motion.get("max_degree")
            fields["has_omega"] = motion.get("has_omega")
        temporal = model.get("temporal")
        if isinstance(temporal, dict):
            fields["has_gate"] = temporal.get("has_gate")
            fields["cull_mode"] = temporal.get("cull_mode")
            fields["cull_threshold"] = temporal.get("cull_threshold")
            fields["opacity_floor"] = temporal.get("opacity_floor")
        appearance = model.get("appearance")
        if isinstance(appearance, dict):
            fields["appearance_mode"] = appearance.get("mode")
            fields["sh_degree"] = appearance.get("sh_degree")
            fields["color_clamp"] = appearance.get("color_clamp")

    timeline = meta.get("timeline")
    if isinstance(timeline, dict):
        fields["time_units"] = timeline.get("units")
        fields["clock_domain"] = timeline.get("clock_domain")
        fields["playback_window"] = timeline.get("playback_window")
        if timeline.get("time_span_seconds") is not None:
            fields["time_span_seconds"] = timeline["time_span_seconds"]
        if timeline.get("n_frames") is not None:
            fields["n_frames"] = timeline["n_frames"]

    chunking = meta.get("chunking")
    if isinstance(chunking, dict):
        fields["chunk_strategy"] = chunking.get("strategy")
        fields["group_count"] = chunking.get("group_count")
    chunks = meta.get("chunks")
    if isinstance(chunks, list):
        fields["chunk_count"] = len(chunks)
    cameras = meta.get("cameras")
    if isinstance(cameras, list):
        fields["camera_count"] = len(cameras)
    prov = meta.get("provenance")
    if isinstance(prov, dict) and prov.get("source_format"):
        fields["source_format"] = prov["source_format"]

    return {"kind": "k4d", "fields": fields}


def summary(path: Path, storage: str) -> dict[str, Any]:
    return _summarize_k4d(path, storage)
