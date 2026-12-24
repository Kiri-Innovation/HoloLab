"""Read-only format-library adapters with cached scan results; no format parsing."""

from __future__ import annotations

import asyncio
import base64
import json
import random
import struct
import threading
from collections.abc import Callable, Iterator
from dataclasses import asdict
from importlib import import_module
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse, Response, StreamingResponse

from hololab.node.colmap4d_dense_preview import (
    build_point_map_preview_json,
    dense_metadata_extra_paths,
    dense_points_extra_paths,
    detect_dense_capabilities,
    iter_streamed_point_map_chunks,
)
from hololab.node.format_preview_cache import (
    FormatPreviewCache,
    SourceChangedError,
    library_identity,
    scan_key,
)

_U64 = struct.Struct("<Q")
_POINT = struct.Struct("<QdddBBBdQ")
_POINT_TIME = struct.Struct("<Qq")
_FIRST_CHUNK_CAP = 10_000
DEFAULT_MAX_TRACKS = 4096
_TRACK_PREVIEW_HEADER_PREFIX = struct.Struct("<8sIIII")


def _encode_point_chunk(
    *,
    chunk_index: int,
    total: int,
    shown: int,
    chunk_records: list[bytes],
    chunk_times: dict[int, int],
    done: bool,
    extra: dict | None = None,
) -> bytes:
    points_bytes = _U64.pack(len(chunk_records)) + b"".join(chunk_records)
    times_bytes = _U64.pack(len(chunk_times)) + b"".join(
        _POINT_TIME.pack(pid, t_ns) for pid, t_ns in sorted(chunk_times.items())
    )
    payload = {
        "format": "colmap4d",
        "part": "points",
        "chunk_index": chunk_index,
        "total": total,
        "shown": shown,
        "chunk_shown": len(chunk_records),
        "done": done,
        "files": [
            {"name": "points3D.bin", "base64": base64.b64encode(points_bytes).decode("ascii")},
            {"name": "points_t.bin", "base64": base64.b64encode(times_bytes).decode("ascii")},
        ],
    }
    if extra:
        payload.update(extra)
    return (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")


def _encode_stream_error(message: str) -> bytes:
    payload = {
        "format": "colmap4d",
        "part": "points",
        "error": message,
        "done": True,
    }
    return (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")


def _select_point_indices(total: int, *, budget: int, offset: int, limit: int | None) -> list[int]:
    if limit is not None:
        return list(range(min(offset, total), min(offset + limit, total)))
    take = min(total, budget)
    if take == total:
        return list(range(total))
    rng = random.Random(0)
    return [rng.randrange(i * total // take, (i + 1) * total // take) for i in range(take)]


def _iter_streamed_v2_point_chunks(
    library,
    path: Path,
    *,
    budget: int,
    offset: int,
    limit: int | None,
    chunk_size: int,
    cancel_event: threading.Event,
    tracks_mode: Literal["sampled", "all"] | None = None,
    max_tracks: int | None = None,
) -> Iterator[bytes]:
    full_flag = tracks_mode == "all"
    eff_max_tracks = (
        max_tracks
        if max_tracks is not None
        else (
            int(getattr(library, "DEFAULT_MAX_TRACKS", DEFAULT_MAX_TRACKS))
            if tracks_mode == "sampled"
            else None
        )
    )
    plan = None
    if limit is None and offset == 0:
        plan_fn = getattr(library, "plan_v2_track_first_preview", None)
        if callable(plan_fn):
            if full_flag or eff_max_tracks is not None:
                plan = plan_fn(
                    path, budget=budget, max_tracks=eff_max_tracks, full=full_flag, seed=0
                )
            else:
                plan = plan_fn(path, budget=budget, seed=0)
    extra_meta: dict | None = None
    if plan is not None:
        total = plan.total_points
        indices = plan.selected_point_indices
        if tracks_mode is not None or max_tracks is not None:
            extra_meta = {
                "tracks_mode": "all" if full_flag else "sampled",
                "total_tracks": plan.total_tracks,
                "selected_tracks": len(plan.selected_tids),
                "sampled_tracks": plan.sampled_tracks,
                "untracked_total": plan.untracked_total,
                "untracked_shown": plan.untracked_shown,
                "target_shown": len(indices),
            }
    else:
        total = int(library.v2_point_count(path))
        indices = (
            list(range(total))
            if (full_flag and limit is None and offset == 0)
            else _select_point_indices(total, budget=budget, offset=offset, limit=limit)
        )
        if tracks_mode is not None or max_tracks is not None:
            extra_meta = {
                "tracks_mode": "all" if full_flag else "sampled",
                "total_tracks": 0,
                "selected_tracks": 0,
                "sampled_tracks": False,
                "target_shown": len(indices),
            }
    if not indices:
        yield _encode_point_chunk(
            chunk_index=0,
            total=total,
            shown=0,
            chunk_records=[],
            chunk_times={},
            done=True,
            extra=extra_meta,
        )
        return

    first_limit = min(_FIRST_CHUNK_CAP, chunk_size) if len(indices) > chunk_size else chunk_size
    chunk_index = 0
    shown_total = 0

    def next_chunk_cap(idx: int) -> int:
        return first_limit if idx == 0 else chunk_size

    cap = next_chunk_cap(0)
    records: list[bytes] = []
    chunk_times: dict[int, int] = {}
    total_selected = len(indices)

    for emitted, (pt, t_ns) in enumerate(library.iter_v2_point_records(path, indices), start=1):
        if (emitted & 0x3FF) == 0 and cancel_event.is_set():
            return
        records.append(_POINT.pack(pt.id, *pt.xyz, *pt.rgb, pt.error, 0))
        if t_ns is not None:
            chunk_times[pt.id] = t_ns
        is_last = emitted == total_selected
        if len(records) >= cap or is_last:
            shown_total += len(records)
            yield _encode_point_chunk(
                chunk_index=chunk_index,
                total=total,
                shown=shown_total,
                chunk_records=records,
                chunk_times=chunk_times,
                done=is_last,
                extra=extra_meta,
            )
            chunk_index += 1
            cap = next_chunk_cap(chunk_index)
            records = []
            chunk_times = {}
            if is_last:
                return


def _iter_streamed_point_chunks(
    library,
    path: Path,
    *,
    budget: int,
    offset: int,
    limit: int | None,
    chunk_size: int,
    cancel_event: threading.Event,
    tracks_mode: Literal["sampled", "all"] | None = None,
    max_tracks: int | None = None,
) -> Iterator[bytes]:
    is_v2_fn = getattr(library, "is_v2_preview_dir", None)
    if callable(is_v2_fn) and is_v2_fn(path):
        yield from _iter_streamed_v2_point_chunks(
            library,
            path,
            budget=budget,
            offset=offset,
            limit=limit,
            chunk_size=chunk_size,
            cancel_event=cancel_event,
            tracks_mode=tracks_mode,
            max_tracks=max_tracks,
        )
        return
    root = library._directory(path)
    table = library._table(root, "points3D")
    times_table = library._table(root, "points_t", optional=True)
    total = library._point_count(table)
    indices = _select_point_indices(total, budget=budget, offset=offset, limit=limit)
    if not indices:
        yield _encode_point_chunk(
            chunk_index=0,
            total=total,
            shown=0,
            chunk_records=[],
            chunk_times={},
            done=True,
        )
        return

    first_limit = min(_FIRST_CHUNK_CAP, chunk_size) if len(indices) > chunk_size else chunk_size
    chunk_index = 0
    shown_total = 0

    def next_chunk_cap(idx: int) -> int:
        return first_limit if idx == 0 else chunk_size

    if table.suffix == ".txt":
        target_pos = 0
        target = indices[0]
        records: list[bytes] = []
        ids: set[int] = set()
        cap = next_chunk_cap(0)
        for row, line in enumerate(library._text_rows(table)):
            if (row & 0x3FFF) == 0 and cancel_event.is_set():
                return
            if row != target:
                continue
            fields = line.split(maxsplit=8)
            if len(fields) < 8:
                raise ValueError("Invalid point row")
            pid = int(fields[0])
            x, y, z = float(fields[1]), float(fields[2]), float(fields[3])
            r, g, b = int(fields[4]), int(fields[5]), int(fields[6])
            err = float(fields[7])
            records.append(_POINT.pack(pid, x, y, z, r, g, b, err, 0))
            ids.add(pid)
            target_pos += 1
            is_last = target_pos == len(indices)
            if len(records) >= cap or is_last:
                shown_total += len(records)
                times = library._selected_times(times_table, ids, point=True) if ids else {}
                yield _encode_point_chunk(
                    chunk_index=chunk_index,
                    total=total,
                    shown=shown_total,
                    chunk_records=records,
                    chunk_times=times,
                    done=is_last,
                )
                chunk_index += 1
                cap = next_chunk_cap(chunk_index)
                records = []
                ids = set()
                if is_last:
                    return
            target = indices[target_pos]
        raise ValueError("Truncated point table")

    # Binary points3D.bin single-pass streaming scan.
    size = table.stat().st_size
    times_bin_stream = None
    times_bin_count = 0
    try:
        if times_table is not None and times_table.suffix == ".bin":
            t_size = times_table.stat().st_size
            if t_size < 8:
                raise ValueError("Truncated timestamp count")
            times_bin_stream = times_table.open("rb")
            times_bin_count = _U64.unpack(times_bin_stream.read(8))[0]
            if t_size != 8 + times_bin_count * 16:
                raise ValueError("Invalid timestamp table length")

        with table.open("rb") as stream:
            count = _U64.unpack(library._read(stream, 8))[0]
            if count > max(size - 8, 0) // 51 or (count == 0 and size != 8):
                raise ValueError("Invalid point count")
            pos = 8
            target_pos = 0
            target = indices[0]
            records = []
            chunk_times: dict[int, int] = {}
            unmatched_ids: set[int] = set()
            cap = next_chunk_cap(0)
            last_row = indices[-1]

            for row in range(last_row + 1):
                if (row & 0x3FFF) == 0 and cancel_event.is_set():
                    return
                header = library._read(stream, 51)
                tracks = _U64.unpack_from(header, 43)[0]
                end = pos + 51 + tracks * 8
                if end > size:
                    raise ValueError("Truncated point tracks")
                if row == target:
                    pid = _U64.unpack_from(header, 0)[0]
                    # Zero track count while preserving exact 43-byte geometry/rgb/error payload.
                    records.append(header[:43] + b"\0" * 8)
                    if times_bin_stream is not None:
                        if row < times_bin_count:
                            times_bin_stream.seek(8 + row * 16)
                            t_pid, t_ns = _POINT_TIME.unpack(times_bin_stream.read(16))
                            if t_pid == pid:
                                chunk_times[pid] = t_ns
                            else:
                                unmatched_ids.add(pid)
                        else:
                            unmatched_ids.add(pid)
                    elif times_table is not None:
                        unmatched_ids.add(pid)

                    target_pos += 1
                    is_last = target_pos == len(indices)
                    if is_last and last_row == count - 1 and end != size:
                        raise ValueError("Trailing point bytes")
                    if len(records) >= cap or is_last:
                        if unmatched_ids:
                            chunk_times.update(
                                library._selected_times(times_table, unmatched_ids, point=True)
                            )
                        shown_total += len(records)
                        yield _encode_point_chunk(
                            chunk_index=chunk_index,
                            total=total,
                            shown=shown_total,
                            chunk_records=records,
                            chunk_times=chunk_times,
                            done=is_last,
                        )
                        chunk_index += 1
                        cap = next_chunk_cap(chunk_index)
                        records = []
                        chunk_times = {}
                        unmatched_ids = set()
                        if is_last:
                            return
                    target = indices[target_pos]
                if tracks:
                    stream.seek(tracks * 8, 1)
                pos = end
    finally:
        if times_bin_stream is not None:
            times_bin_stream.close()


def mount_format_previews(app: FastAPI, resolve_path: Callable[[str], Path | None]) -> None:
    slots = asyncio.Semaphore(2)
    cache = FormatPreviewCache()

    @app.get("/_format/colmap4d/{sub:path}")
    async def colmap4d_preview(
        sub: str,
        part: Literal["metadata", "cameras", "points", "tracks"] = "metadata",
        budget: int = Query(default=200_000, ge=1, le=200_000),
        offset: int = Query(default=0, ge=0, le=1_000_000_000),
        limit: int | None = Query(default=None, ge=1, le=200_000),
        stream: bool = Query(default=False),
        chunk: int = Query(default=20_000, ge=1, le=100_000),
        tracks_mode: Literal["sampled", "all"] | None = Query(default=None),
        max_tracks: int | None = Query(default=None, ge=1, le=1_000_000),
        raw: bool = Query(default=False),
    ):
        if not sub or Path(sub).is_absolute() or ".." in sub.split("/") or "\\" in sub:
            raise HTTPException(403, "path outside workspace")
        path = resolve_path(sub)
        if path is None or not path.is_dir():
            # Legacy URLs appending /sparse/0 or /sparse still resolve to a v2 root dir.
            parent_sub = None
            clean_sub = sub.rstrip("/")
            if clean_sub.endswith("/sparse/0"):
                parent_sub = clean_sub[: -len("/sparse/0")]
            elif clean_sub.endswith("/sparse"):
                parent_sub = clean_sub[: -len("/sparse")]
            if parent_sub:
                candidate = resolve_path(parent_sub)
                if (
                    candidate is not None
                    and candidate.is_dir()
                    and (candidate / "manifest.json").is_file()
                ):
                    path = candidate
        if path is None or not path.is_dir():
            raise HTTPException(404, "preview directory not found")
        if part == "cameras" and limit is not None and limit > 100_000:
            raise HTTPException(422, "camera page limit exceeds 100000")
        if stream and part != "points":
            raise HTTPException(422, "stream is only supported for part=points")
        if raw and part != "tracks":
            raise HTTPException(422, "raw is only supported for part=tracks")
        if (tracks_mode is not None or max_tracks is not None) and part not in ("tracks", "points"):
            raise HTTPException(
                422, "tracks_mode/max_tracks are only supported for part=tracks or part=points"
            )
        if tracks_mode == "all" and max_tracks is not None:
            raise HTTPException(422, "max_tracks cannot be combined with tracks_mode=all")
        try:
            library = import_module("colmap4d.preview")
        except ImportError as exc:
            raise HTTPException(
                503, "Install hololab[preview-colmap4d] on this compute node"
            ) from exc

        if stream:
            # Resolve active point source (standard points3D vs unified/legacy point_map)
            # upfront so 404/422/503 return clean HTTP errors before opening the NDJSON stream.
            try:
                caps = await asyncio.to_thread(
                    detect_dense_capabilities,
                    library,
                    path,
                    probe_dense_if_points3d=False,
                )
            except FileNotFoundError as exc:
                raise HTTPException(404, str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(503, str(exc)) from exc
            except (ValueError, OSError) as exc:
                raise HTTPException(422, str(exc)) from exc

            use_point_map = caps.point_source == "point_map"
            if not use_point_map:
                if caps.point_source == "none" and caps.dense_diagnostic:
                    raise HTTPException(422, caps.dense_diagnostic)
                try:
                    is_v2_fn = getattr(library, "is_v2_preview_dir", None)
                    if callable(is_v2_fn) and await asyncio.to_thread(is_v2_fn, path):
                        await asyncio.to_thread(library.v2_point_count, path)
                    else:
                        root = await asyncio.to_thread(library._directory, path)
                        await asyncio.to_thread(library._table, root, "points3D")
                except FileNotFoundError as exc:
                    raise HTTPException(404, str(exc)) from exc
                except (ValueError, OSError) as exc:
                    raise HTTPException(422, str(exc)) from exc

            try:
                implementation = library_identity(library)
            except OSError:
                implementation = None

            eff_max_tracks = (
                max_tracks
                if max_tracks is not None
                else (
                    int(getattr(library, "DEFAULT_MAX_TRACKS", DEFAULT_MAX_TRACKS))
                    if tracks_mode == "sampled"
                    else None
                )
            )

            def fingerprint() -> str | None:
                if implementation is None:
                    return None
                extra: tuple[Path, ...] = ()
                if use_point_map:
                    try:
                        extra = tuple(dense_points_extra_paths(library, path))
                    except (FileNotFoundError, ValueError, OSError):
                        return None
                return scan_key(
                    path,
                    "points",
                    (
                        "stream-v2" if use_point_map else "stream-v1",
                        budget,
                        offset,
                        limit,
                        chunk,
                        tracks_mode,
                        eff_max_tracks,
                    ),
                    implementation,
                    extra_paths=extra,
                )

            key = await asyncio.to_thread(fingerprint)
            if key is not None:
                cached_body = await asyncio.to_thread(cache.get, key)
                if cached_body is not None and await asyncio.to_thread(fingerprint) == key:

                    async def replay():
                        for line in cached_body.splitlines(keepends=True):
                            yield line

                    return StreamingResponse(
                        replay(),
                        media_type="application/x-ndjson",
                        headers={"X-HoloLab-Preview-Cache": "hit"},
                    )

            async def event_stream():
                loop = asyncio.get_running_loop()
                queue: asyncio.Queue[tuple[str, bytes | str | None]] = asyncio.Queue(maxsize=4)
                cancel_event = threading.Event()
                accumulated = bytearray()
                cacheable = key is not None

                def put_event(item: tuple[str, bytes | str | None]) -> bool:
                    future = asyncio.run_coroutine_threadsafe(queue.put(item), loop)
                    while not cancel_event.is_set():
                        try:
                            future.result(timeout=0.1)
                            return True
                        except TimeoutError:
                            continue
                    future.cancel()
                    return False

                def produce():
                    try:
                        chunk_iter = (
                            iter_streamed_point_map_chunks(
                                library,
                                path,
                                budget=budget,
                                offset=offset,
                                limit=limit,
                                chunk_size=chunk,
                                cancel_event=cancel_event,
                            )
                            if use_point_map
                            else _iter_streamed_point_chunks(
                                library,
                                path,
                                budget=budget,
                                offset=offset,
                                limit=limit,
                                chunk_size=chunk,
                                cancel_event=cancel_event,
                                tracks_mode=tracks_mode,
                                max_tracks=max_tracks,
                            )
                        )
                        for line in chunk_iter:
                            if not put_event(("data", line)):
                                return
                        if cancel_event.is_set():
                            return
                        if key is not None and fingerprint() != key:
                            put_event(
                                (
                                    "error",
                                    "Preview source changed during preparation; retry the request",
                                )
                            )
                            return
                        put_event(("eof", None))
                    except Exception as exc:
                        if not cancel_event.is_set():
                            put_event(("error", str(exc) or type(exc).__name__))

                async with slots:
                    worker = asyncio.create_task(asyncio.to_thread(produce))
                    completed = False
                    try:
                        while True:
                            kind, payload = await queue.get()
                            if kind == "data":
                                assert isinstance(payload, bytes)
                                if (
                                    cacheable
                                    and len(accumulated) + len(payload) <= cache.max_entry_bytes
                                ):
                                    accumulated.extend(payload)
                                else:
                                    cacheable = False
                                yield payload
                            elif kind == "error":
                                cacheable = False
                                yield _encode_stream_error(str(payload))
                                return
                            elif kind == "eof":
                                completed = True
                                break
                    finally:
                        cancel_event.set()
                        while not queue.empty():
                            try:
                                queue.get_nowait()
                            except asyncio.QueueEmpty:
                                break
                        await worker
                    if completed and cacheable and key is not None and accumulated:
                        await asyncio.to_thread(cache.put, key, bytes(accumulated))

            return StreamingResponse(
                event_stream(),
                media_type="application/x-ndjson",
                headers={"X-HoloLab-Preview-Cache": "miss"},
            )

        def call():
            caps_for_points = (
                detect_dense_capabilities(
                    library,
                    path,
                    probe_dense_if_points3d=False,
                )
                if part == "points"
                else None
            )
            use_pm_json = (
                caps_for_points is not None and caps_for_points.point_source == "point_map"
            )

            def compute():
                if part == "metadata":
                    result = asdict(library.inspect_components(path))
                    caps = detect_dense_capabilities(library, path)
                    result["point_source"] = caps.point_source
                    result["points3d_count"] = caps.points3d_count
                    result["dense_sources"] = list(caps.dense_sources)
                    result["dense_image_count"] = caps.dense_image_count
                    result["dense_total_pixels"] = caps.dense_total_pixels
                    result["dense_source_format"] = caps.dense_source_format
                    result["dense_fields"] = list(caps.dense_fields)
                    result["dense_time_sync_status"] = caps.dense_time_sync_status
                    result["dense_clock_domains"] = list(caps.dense_clock_domains)
                    result["dense_diagnostic"] = caps.dense_diagnostic
                elif part == "tracks":
                    if tracks_mode == "all":
                        trk = library.preview_tracks(path, full=True)
                    elif tracks_mode == "sampled" or max_tracks is not None:
                        effective_cap = (
                            max_tracks
                            if max_tracks is not None
                            else int(getattr(library, "DEFAULT_MAX_TRACKS", DEFAULT_MAX_TRACKS))
                        )
                        trk = library.preview_tracks(path, max_tracks=effective_cap, seed=0)
                    else:
                        trk = library.preview_tracks(path, budget=budget)
                    if raw:
                        return trk.files["tracks_preview.bin"]
                    result = asdict(trk)
                    result["files"] = [
                        {"name": name, "base64": base64.b64encode(data).decode("ascii")}
                        for name, data in result["files"].items()
                    ]
                elif part == "points" and use_pm_json:
                    result = build_point_map_preview_json(
                        library,
                        path,
                        budget=budget,
                        offset=offset,
                        limit=limit,
                    )
                else:
                    if (
                        part == "points"
                        and caps_for_points is not None
                        and caps_for_points.point_source == "none"
                        and caps_for_points.dense_diagnostic
                    ):
                        raise ValueError(caps_for_points.dense_diagnostic)
                    pf_kwargs: dict = {
                        "part": part,
                        "budget": budget,
                        "offset": offset,
                        "limit": limit,
                    }
                    if part == "points" and (tracks_mode is not None or max_tracks is not None):
                        if tracks_mode == "all":
                            pf_kwargs["full"] = True
                        else:
                            pf_kwargs["max_tracks"] = (
                                max_tracks
                                if max_tracks is not None
                                else int(getattr(library, "DEFAULT_MAX_TRACKS", DEFAULT_MAX_TRACKS))
                            )
                    result = asdict(library.preview_files(path, **pf_kwargs))
                    result["files"] = [
                        {"name": name, "base64": base64.b64encode(data).decode("ascii")}
                        for name, data in result["files"].items()
                    ]
                return JSONResponse({"format": "colmap4d", "part": part, "result": result}).body

            try:
                implementation = library_identity(library)
            except OSError:
                # An unreadable library source must not break a working import.
                return compute()

            def fingerprint() -> str | None:
                if part == "points" and use_pm_json:
                    try:
                        extra = tuple(dense_points_extra_paths(library, path))
                    except (FileNotFoundError, ValueError, OSError):
                        return None
                    return scan_key(
                        path,
                        "points",
                        ("point-map-json-v1", budget, offset, limit),
                        implementation,
                        extra_paths=extra,
                    )
                if part == "metadata":
                    try:
                        extra = tuple(dense_metadata_extra_paths(library, path))
                    except (FileNotFoundError, ValueError, OSError):
                        extra = ()
                    return scan_key(
                        path,
                        "metadata",
                        (budget, offset, limit),
                        implementation,
                        extra_paths=extra,
                    )
                eff_max_tracks = (
                    max_tracks
                    if max_tracks is not None
                    else (
                        int(getattr(library, "DEFAULT_MAX_TRACKS", DEFAULT_MAX_TRACKS))
                        if tracks_mode == "sampled"
                        else None
                    )
                )
                if part == "tracks":
                    return scan_key(
                        path,
                        "tracks",
                        (budget, offset, limit, tracks_mode, eff_max_tracks, raw),
                        implementation,
                    )
                if part == "points":
                    return scan_key(
                        path,
                        "points",
                        (budget, offset, limit, tracks_mode, eff_max_tracks),
                        implementation,
                    )
                return scan_key(path, part, (budget, offset, limit), implementation)

            return cache.render(fingerprint, compute)

        try:
            async with slots:
                body = await asyncio.to_thread(call)
        except SourceChangedError as exc:
            raise HTTPException(409, str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc
        except (ValueError, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc
        if part == "tracks" and raw:
            headers: dict[str, str] = {}
            if len(body) >= _TRACK_PREVIEW_HEADER_PREFIX.size:
                magic, flags, total_tracks, shown_tracks, _runs = (
                    _TRACK_PREVIEW_HEADER_PREFIX.unpack_from(body, 0)
                )
                if magic == b"C4TP0001":
                    sampled_flag = bool(flags & 0x01)
                    resolved_mode = (
                        tracks_mode
                        if tracks_mode is not None
                        else ("sampled" if (max_tracks is not None or sampled_flag) else "all")
                    )
                    headers = {
                        "X-HoloLab-Tracks-Mode": resolved_mode,
                        "X-HoloLab-Tracks-Sampled": "true" if sampled_flag else "false",
                        "X-HoloLab-Tracks-Total": str(total_tracks),
                        "X-HoloLab-Tracks-Shown": str(shown_tracks),
                    }
                    if max_tracks is not None:
                        headers["X-HoloLab-Tracks-Max"] = str(max_tracks)
                    elif tracks_mode == "sampled":
                        headers["X-HoloLab-Tracks-Max"] = str(
                            int(getattr(library, "DEFAULT_MAX_TRACKS", DEFAULT_MAX_TRACKS))
                        )
            return Response(body, media_type="application/octet-stream", headers=headers)
        return Response(body, media_type="application/json")
