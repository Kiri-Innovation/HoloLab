"""Bounded global spatiotemporal random sampling adapter for COLMAP4D point_map previews.

Unifies ``point_map`` preview loading with standard ``points3D`` streaming:

- Uses the official ``colmap4d.point_map`` SDK (``load_point_maps_manifest``,
  ``read_point_map_with_ray_grid``, ``sample_point_map_pixels``) covering:
  * Unified ``.c4pm`` (manifest v2): ``XYZ``, ``XYZRGB``, ``D``, ``RGBD``,
    ``XYZD``, ``XYZRGBD`` with decoupled ``ray_grid`` OR standard COLMAP
    camera unprojection (``PINHOLE``, ``SIMPLE_PINHOLE``, ``RADIAL``,
    ``OPENCV``, ``OPENCV_FISHEYE``).
  * Legacy v0 ``point_maps.json`` + ``point_maps/<IMAGE_ID>.npy``.
  * Legacy v1 ``z_depth`` ``depth_maps.json`` + ``ray_grids.json``.
- Performs true global uniform random subsampling across ALL spatiotemporal
  candidate pixels on the server BEFORE transmission, under the same overall
  budget as standard ``points3D`` (default 200,000 points, deterministic seed):
  * Uses ``multivariate_hypergeometric`` over per-frame grid sizes ``H_i * W_i``
    (never fixed ``budget / F``) so unequal frame resolutions, mixed cameras,
    and unequal valid-pixel densities are sampled with exact global fairness.
  * When invalid/masked pixels cause Round 1 to fall short of ``budget``, runs
    a bounded disjoint refill round with a bounded uniform reservoir of size
    ``budget - kept`` so inclusion probability stays globally uniform.
  * Visits frames in deterministic low-discrepancy spatiotemporal order so
    even Chunk 0 spans ``[t_min .. t_max]`` and all cameras.
  * Keeps peak memory strictly bounded (one frame + at most one RGB PNG at a
    time; never materializes all 44M+ points).
- Preserves each ``point_map``'s own time-center semantics via a dedicated
  adapter layer (honoring explicit per-point-map time centers or explicit
  timeless markers when provided by the SDK/manifest, defaulting to the
  associated observation's ``times.*`` timestamp only when omitted, and never
  fabricating timestamps for timeless models).
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import numbers
import os
import struct
import threading
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any, Literal

_U64 = struct.Struct("<Q")
_POINT_RECORD = struct.Struct("<QdddBBBdQ")
_POINT_TIME = struct.Struct("<Qq")
_FIRST_CHUNK_CAP = 10_000
_DEFAULT_FALLBACK_RGB = (200, 200, 200)
_MAX_RAY_GRID_CACHE = 4
_MAX_STAT_MANIFEST_FILES = 2_000
_MAX_REFILL_DRAWS_FLOOR = 1_000_000

_DENSE_SIDE_PREFIXES = ("ray_grid", "ray_depth", "depth_map", "point_map")


@dataclass(frozen=True)
class DenseCapabilities:
    """Detected point-cloud source capabilities for a COLMAP4D model directory."""

    point_source: Literal["points3d", "point_map", "none"]
    points3d_count: int | None
    has_points3d: bool
    dense_sources: tuple[str, ...]
    dense_image_count: int | None
    dense_total_pixels: int | None = None
    dense_source_format: str | None = None
    dense_fields: tuple[str, ...] = ()
    dense_time_sync_status: str | None = None
    dense_clock_domains: tuple[str, ...] = ()
    dense_diagnostic: str | None = None


@dataclass(frozen=True)
class _CandidateFrame:
    """One registered COLMAP image paired with its indexed point_map metadata."""

    image_id: int
    camera_id: int
    image_name: str
    qvec: tuple[float, float, float, float]
    tvec: tuple[float, float, float]
    meta: Any
    height: int
    width: int
    num_pixels: int
    time_ns: int | None


def _import_optional_module(name: str):
    try:
        return import_module(name)
    except ImportError:
        return None


def _import_numpy():
    try:
        import numpy as np
    except ImportError as exc:
        raise RuntimeError(
            "NumPy is required on the compute node for COLMAP4D point_map previews"
        ) from exc
    return np


def _import_pil_image():
    try:
        from PIL import Image
    except ImportError:
        return None
    return Image


def dense_library_sources() -> tuple[tuple[str, str], ...]:
    """Return ``(resolved_path, sha256)`` tuples for adapter + SDK modules.

    Included in ``FormatPreviewCache`` identity so any change to this adapter or
    the installed ``colmap4d.point_map`` / ``colmap4d.ray_depth`` SDK invalidates
    stale cache entries automatically.
    """
    paths: list[Path] = [Path(__file__)]
    for mod_name in ("colmap4d.point_map", "colmap4d.ray_depth"):
        mod = _import_optional_module(mod_name)
        mod_file = getattr(mod, "__file__", None) if mod is not None else None
        if mod_file:
            paths.append(Path(mod_file))
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for p in paths:
        try:
            resolved = str(p.resolve())
            if resolved in seen:
                continue
            seen.add(resolved)
            out.append((resolved, hashlib.sha256(p.read_bytes()).hexdigest()))
        except OSError:
            continue
    return tuple(out)


def _resolve_images_root(path: Path, sparse: Path) -> Path:
    """Resolve the sibling ``images/`` directory matching ``colmap4d.preview`` rules."""
    pixels = path / "images"
    if not pixels.exists() and path.name == "0" and path.parent.name == "sparse":
        pixels = path.parent.parent / "images"
    elif not pixels.exists() and path.name == "sparse":
        pixels = path.parent / "images"
    elif not pixels.exists() and sparse != path:
        if sparse.name == "0" and sparse.parent.name == "sparse":
            cand = sparse.parent.parent / "images"
            if cand.exists():
                return cand
        elif sparse.name == "sparse":
            cand = sparse.parent / "images"
            if cand.exists():
                return cand
    return pixels


def _safe_image_file(images_root: Path, image_name: str) -> Path | None:
    """Return a validated regular image file inside ``images_root``, rejecting escapes."""
    if not image_name or image_name.startswith("/") or "\\" in image_name:
        return None
    parts = image_name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    if not images_root.exists() or images_root.is_symlink() or not images_root.is_dir():
        return None
    cur = images_root
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            return None
    if not cur.is_file():
        return None
    try:
        cur.resolve().relative_to(images_root.resolve())
    except ValueError:
        return None
    return cur


def _resolve_manifest_relpath(sparse: Path, relpath: str) -> Path | None:
    """Resolve a manifest-declared relative path strictly within ``sparse``."""
    if not relpath or relpath.startswith("/") or "\\" in relpath:
        return None
    parts = relpath.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return sparse.joinpath(*parts)


def _is_v2_dir(library, path: Path) -> bool:
    fn = getattr(library, "is_v2_preview_dir", None)
    return bool(callable(fn) and fn(path))


def _has_points3d_fast(library, sparse: Path) -> tuple[bool, int | None]:
    """O(1) check for non-empty ``points3D`` without scanning huge TXT files."""
    if _is_v2_dir(library, sparse):
        count = int(library.v2_point_count(sparse))
        return count > 0, count
    table = library._table(sparse, "points3D", optional=True)
    if table is None:
        return False, 0
    if table.suffix == ".bin":
        count = library._point_count(table)
        return count > 0, count
    first_row = next(library._text_rows(table), None)
    if first_row is None:
        return False, 0
    return True, None


def _dir_has_dense_markers(sparse: Path) -> bool:
    """Fast O(1) top-level check for point_map / depth_map sidecar markers."""
    try:
        for entry in os.scandir(sparse):
            if entry.name.lower().startswith(_DENSE_SIDE_PREFIXES):
                return True
    except OSError:
        return False
    return False


def _read_cameras_map(library, sparse: Path) -> dict[int, Any]:
    """Read COLMAP ``cameras.{bin,txt}`` (v2 or legacy v1) as ``colmap_io.Camera``."""
    colmap_io = _import_optional_module("colmap4d.colmap_io")
    if colmap_io is None:
        return {}
    if _is_v2_dir(library, sparse):
        v2_bin = _import_optional_module("colmap4d.v2.binary")
        if v2_bin is None:
            return {}
        manifest = v2_bin.read_manifest(sparse)
        cam_path = v2_bin.resolve_table_path(sparse, manifest, "cameras")
        _, cams_v2 = v2_bin.read_table_file(cam_path, "cameras")
        out: dict[int, Any] = {}
        for cid, cam in cams_v2.items():
            if getattr(cam, "intrinsics_kind", "parametric") == "parametric":
                out[int(cid)] = colmap_io.Camera(
                    int(cam.camera_id),
                    cam.model,
                    int(cam.width),
                    int(cam.height),
                    list(cam.params),
                )
        return out
    table = library._table(sparse, "cameras", optional=True)
    if table is None:
        return {}
    if table.suffix == ".bin":
        return colmap_io.read_cameras_bin(table)
    return colmap_io.read_cameras_txt(table)


def _read_v2_image_headers_fast(
    v2_bin: Any,
    img_path: Path,
    wanted_ids: set[int] | None = None,
) -> list[
    tuple[
        int,
        int,
        str,
        bool,
        tuple[float, float, float, float] | None,
        tuple[float, float, float] | None,
        int | None,
    ]
]:
    """Read v2 ``images.bin`` headers (id, camera_id, name, pose, time_ns) without decoding points2D.

    A Stage 2 tracked ``images.bin`` can store millions of 2D observations (>100 MB),
    whereas capability probing and point-map frame loading only need fixed per-image
    headers. Falls back to ``v2_bin.read_table_file`` if private binary layout symbols
    are unavailable (e.g. mocked SDK in tests).
    """
    idx_struct = getattr(v2_bin, "_INDEX_ENTRY", None)
    img_core = getattr(v2_bin, "_IMG_CORE", None)
    flag_pose = getattr(v2_bin, "_IMG_FLAG_HAS_POSE", None)
    flag_time = getattr(v2_bin, "_IMG_FLAG_HAS_TIME", None)
    flags_known = getattr(v2_bin, "_IMG_FLAGS_KNOWN", None)
    pose_struct = getattr(v2_bin, "_POSE_STRUCT", None)
    i64_struct = getattr(v2_bin, "_I64", None)
    read_hdr = getattr(v2_bin, "read_table_header", None)
    if (
        idx_struct is None
        or img_core is None
        or flag_pose is None
        or flag_time is None
        or flags_known is None
        or pose_struct is None
        or i64_struct is None
        or not callable(read_hdr)
    ):
        _, images_v2 = v2_bin.read_table_file(img_path, "images")
        out = []
        for iid, im in images_v2.items():
            if wanted_ids is not None and int(iid) not in wanted_ids:
                continue
            has_pose = bool(im.has_pose and im.qvec is not None and im.tvec is not None)
            out.append(
                (
                    int(im.image_id),
                    int(im.camera_id),
                    im.name,
                    has_pose,
                    tuple(im.qvec) if has_pose else None,
                    tuple(im.tvec) if has_pose else None,
                    int(im.time_ns) if im.time_ns is not None else None,
                )
            )
        return out

    header = read_hdr(img_path, "images")
    out = []
    with img_path.open("rb") as fh:
        fh.seek(header.index_offset)
        idx_bytes = header.record_count * idx_struct.size
        idx_raw = fh.read(idx_bytes)
        if len(idx_raw) != idx_bytes:
            raise ValueError(f"{img_path}: truncated index block")
        prev_id: int | None = None
        prev_end = header.payload_offset
        for i in range(header.record_count):
            rid, rec_off, rec_len = idx_struct.unpack_from(idx_raw, i * idx_struct.size)
            if prev_id is not None and rid <= prev_id:
                raise ValueError(
                    f"{img_path}: index record IDs must be strictly ascending "
                    f"(got {rid} after {prev_id})"
                )
            if rec_off < header.payload_offset or rec_off + rec_len > header.file_size:
                raise ValueError(f"{img_path}: index entry {i} (id={rid}) out of payload bounds")
            if rec_off < prev_end:
                raise ValueError(f"{img_path}: overlapping payload entry {i} (id={rid})")
            prev_id = rid
            prev_end = rec_off + rec_len
            if wanted_ids is not None and rid not in wanted_ids:
                continue
            fh.seek(rec_off)
            head = fh.read(min(rec_len, 512))
            if len(head) < img_core.size:
                raise ValueError(f"{img_path}[id={rid}]: truncated image record")
            iid, cid, flags, reserved, name_len = img_core.unpack_from(head, 0)
            if iid != rid:
                raise ValueError(f"{img_path}[id={rid}]: record image_id {iid} != index id {rid}")
            if reserved != 0 or (flags & ~flags_known):
                raise ValueError(
                    f"{img_path}[id={rid}]: invalid image flags 0x{flags:02x} / reserved {reserved}"
                )
            has_pose = bool(flags & flag_pose)
            has_time = bool(flags & flag_time)
            needed = (
                img_core.size
                + name_len
                + (pose_struct.size if has_pose else 0)
                + (8 if has_time else 0)
            )
            if needed > rec_len:
                raise ValueError(f"{img_path}[id={rid}]: truncated image header fields")
            if needed > len(head):
                extra = fh.read(needed - len(head))
                if len(extra) != needed - len(head):
                    raise ValueError(f"{img_path}[id={rid}]: truncated image header fields")
                head = head + extra
            off = img_core.size
            try:
                name = head[off : off + name_len].decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"{img_path}[id={rid}]: invalid UTF-8 image name") from exc
            off += name_len
            qvec = tvec = None
            if has_pose:
                qw, qx, qy, qz, tx, ty, tz = pose_struct.unpack_from(head, off)
                qvec = (qw, qx, qy, qz)
                tvec = (tx, ty, tz)
                off += pose_struct.size
            time_ns = None
            if has_time:
                (time_ns,) = i64_struct.unpack_from(head, off)
            out.append((int(iid), int(cid), name, has_pose, qvec, tvec, time_ns))
        if prev_end != header.file_size:
            raise ValueError(
                f"{img_path}: unindexed trailing payload bytes "
                f"({header.file_size - prev_end} bytes)"
            )
    return out


def _v2_time_sidecars(sparse: Path) -> Any | None:
    """Synthesize ``colmap4d.sidecar.Sidecars`` from ``colmap4d.v2`` manifest + images.bin."""
    v2_bin = _import_optional_module("colmap4d.v2.binary")
    sidecar_mod = _import_optional_module("colmap4d.sidecar")
    if v2_bin is None or sidecar_mod is None or not v2_bin.is_v2_model_dir(sparse):
        return None
    manifest = v2_bin.read_manifest(sparse)
    img_path = v2_bin.resolve_table_path(sparse, manifest, "images")
    headers = _read_v2_image_headers_fast(v2_bin, img_path)
    times = {iid: time_ns for iid, _, _, _, _, _, time_ns in headers if time_ns is not None}
    time_meta: dict[str, Any] = {"time_unit": "ns"}
    if manifest.clock_domain is not None:
        time_meta["clock_domain"] = manifest.clock_domain
    if manifest.time_convention is not None:
        time_meta["time_convention"] = manifest.time_convention
    return sidecar_mod.Sidecars(times=times, time_meta=time_meta)


def _resolve_model_point_map_times(
    sparse: Path,
    pm_sdk: Any,
    active_image_ids: set[int] | None = None,
) -> tuple[dict[int, int | None], str, tuple[str, ...]]:
    """Resolve authoritative per-point_map timestamps via ``colmap4d.point_map.resolve_point_maps_times``.

    Honors SDK ``time_source`` semantics (``explicit`` > ``inherit_image`` > ``none``/``missing``)
    and strictly refuses to merge or fabricate synchronization across distinct ``clock_domain``s:
    - When timed point_maps span multiple distinct ``clock_domain`` values, or when point_map
      ``clock_domain`` conflicts with ``time_meta.json`` while image timestamps exist, returns
      ``None`` for all emitted point timestamps (untimed display, never cross-domain merging)
      alongside an explicit ``time_sync_status``.
    """
    resolve_all = getattr(pm_sdk, "resolve_point_maps_times", None)
    if not callable(resolve_all):
        raise RuntimeError(
            "Installed colmap4d.point_map SDK is missing resolve_point_maps_times; "
            "update colmap4d on this compute node"
        )
    v2_sc = _v2_time_sidecars(sparse)
    resolved_map = resolve_all(sparse, sidecars=v2_sc, include_legacy=True)
    if active_image_ids is not None:
        active = {iid: rt for iid, rt in resolved_map.items() if iid in active_image_ids}
    else:
        active = dict(resolved_map)

    group_fn = getattr(pm_sdk, "group_point_map_times_by_clock_domain", None)
    if callable(group_fn):
        grouped = group_fn(active)
    else:
        grouped = {}
        for iid, rt in active.items():
            if rt.time_ns is not None:
                grouped.setdefault(rt.clock_domain, {})[iid] = rt

    if not grouped:
        return {iid: None for iid in active}, "untimed", ()

    domain_labels = tuple(sorted("<undeclared>" if d is None else str(d) for d in grouped))
    if len(grouped) > 1:
        return {iid: None for iid in active}, "mixed_clock_domains", domain_labels

    has_image_times = any(rt.image_time_ns is not None for rt in active.values())
    if has_image_times and any(
        rt.time_ns is not None and rt.domain_matches_image is False for rt in active.values()
    ):
        return {iid: None for iid in active}, "clock_domain_mismatch_with_images", domain_labels

    out = {iid: rt.time_ns for iid, rt in active.items()}
    return out, "synchronized", domain_labels


def _probe_unified_point_maps(library, sparse: Path) -> tuple[bool, dict[str, Any], str | None]:
    """O(1) manifest-based probe via unified ``colmap4d.point_map.load_point_maps_manifest``."""
    pm_sdk = _import_optional_module("colmap4d.point_map")
    if pm_sdk is None:
        if _dir_has_dense_markers(sparse):
            return (
                False,
                {},
                "Model contains point_map/depth_map data, but colmap4d.point_map SDK is not "
                "installed on this compute node",
            )
        return False, {}, None

    load_manifest = getattr(pm_sdk, "load_point_maps_manifest", None)
    if not callable(load_manifest):
        if _dir_has_dense_markers(sparse):
            return (
                False,
                {},
                "Installed colmap4d.point_map SDK does not expose load_point_maps_manifest; "
                "update colmap4d on this compute node",
            )
        return False, {}, None

    try:
        manifest = load_manifest(sparse, include_legacy=True)
    except Exception as exc:
        return False, {}, f"Invalid point_map manifest: {exc}"

    point_maps = getattr(manifest, "point_maps", None) or {}
    skipped = getattr(manifest, "skipped_legacy_image_ids", None) or {}
    if not point_maps:
        if skipped:
            sample_reason = next(iter(skipped.values()))
            return False, {}, f"No compatible point_map entries: {sample_reason}"
        return False, {}, None

    # Validate decoupled ray_grid references and camera unprojection models in O(F).
    ref_grids = {m.ray_grid_id for m in point_maps.values() if m.ray_grid_id is not None}
    if ref_grids:
        rd_mod = _import_optional_module("colmap4d.ray_depth")
        load_rg = getattr(rd_mod, "load_ray_grids_manifest", None) if rd_mod is not None else None
        if callable(load_rg):
            try:
                ray_grids = load_rg(sparse)
            except Exception as exc:
                return False, {}, f"Invalid ray_grids.json referenced by point_maps: {exc}"
            missing_grids = sorted(rg_id for rg_id in ref_grids if rg_id not in ray_grids)
            if len(missing_grids) == len(ref_grids):
                return (
                    False,
                    {},
                    f"point_maps references missing ray_grid_id(s) {missing_grids[:3]} "
                    "in ray_grids.json",
                )

    needs_camera = any(
        m.has_depth and not m.has_xyz and m.ray_grid_id is None for m in point_maps.values()
    )
    if needs_camera:
        supported_models = set(getattr(pm_sdk, "SUPPORTED_CAMERA_UNPROJECTION_MODELS", ()))
        cams = _read_cameras_map(library, sparse)
        if not cams:
            return (
                False,
                {},
                "point_map contains depth-only 'D' without ray_grid_id, "
                "but cameras table is missing",
            )
        if supported_models:
            # Check referenced cameras (if camera_id declared) or all cameras.
            req_cam_ids = {
                m.camera_id
                for m in point_maps.values()
                if m.has_depth
                and not m.has_xyz
                and m.ray_grid_id is None
                and m.camera_id is not None
            }
            check_cams = [cams[cid] for cid in req_cam_ids if cid in cams] or list(cams.values())
            unsupported = sorted({c.model for c in check_cams if c.model not in supported_models})
            if unsupported and len(unsupported) == len({c.model for c in check_cams}):
                return (
                    False,
                    {},
                    f"point_map 'D' without ray_grid_id uses unsupported camera model(s) "
                    f"{unsupported}; supported: {sorted(supported_models)}",
                )

    total_pixels = sum(
        int(m.pixel_domain.width) * int(m.pixel_domain.height) for m in point_maps.values()
    )
    field_order = getattr(pm_sdk, "POINT_MAP_FIELDS", ("X", "Y", "Z", "R", "G", "B", "D"))
    seen_fields: set[str] = set()
    for m in point_maps.values():
        seen_fields.update(m.fields)
    ordered_fields = tuple(f for f in field_order if f in seen_fields)

    time_sync_status: str | None = None
    clock_domains: tuple[str, ...] = ()
    if callable(getattr(pm_sdk, "resolve_point_maps_times", None)):
        try:
            _, time_sync_status, clock_domains = _resolve_model_point_map_times(sparse, pm_sdk)
        except Exception as exc:
            return False, {}, f"Invalid point_map time metadata: {exc}"

    info = {
        "image_count": len(point_maps),
        "total_pixels": total_pixels,
        "source_format": getattr(manifest, "source_format", None),
        "fields": ordered_fields,
        "time_sync_status": time_sync_status,
        "clock_domains": clock_domains,
    }
    return True, info, None


def detect_dense_capabilities(
    library,
    path: Path,
    *,
    probe_dense_if_points3d: bool = True,
) -> DenseCapabilities:
    """Detect active 3D point source without reading dense payload bodies."""
    sparse = library._directory(path)
    has_p3d, p3d_count = _has_points3d_fast(library, sparse)
    if has_p3d and not probe_dense_if_points3d:
        return DenseCapabilities(
            point_source="points3d",
            points3d_count=p3d_count,
            has_points3d=True,
            dense_sources=(),
            dense_image_count=None,
        )
    has_pm, pm_info, pm_diag = _probe_unified_point_maps(library, sparse)

    dense_sources = ("point_map",) if has_pm else ()
    if has_p3d:
        return DenseCapabilities(
            point_source="points3d",
            points3d_count=p3d_count,
            has_points3d=True,
            dense_sources=dense_sources,
            dense_image_count=pm_info.get("image_count") if has_pm else None,
            dense_total_pixels=pm_info.get("total_pixels") if has_pm else None,
            dense_source_format=pm_info.get("source_format") if has_pm else None,
            dense_fields=pm_info.get("fields", ()) if has_pm else (),
            dense_time_sync_status=pm_info.get("time_sync_status") if has_pm else None,
            dense_clock_domains=pm_info.get("clock_domains", ()) if has_pm else (),
            dense_diagnostic=None,
        )
    if has_pm:
        return DenseCapabilities(
            point_source="point_map",
            points3d_count=0,
            has_points3d=False,
            dense_sources=dense_sources,
            dense_image_count=pm_info["image_count"],
            dense_total_pixels=pm_info["total_pixels"],
            dense_source_format=pm_info["source_format"],
            dense_fields=pm_info["fields"],
            dense_time_sync_status=pm_info.get("time_sync_status"),
            dense_clock_domains=pm_info.get("clock_domains", ()),
            dense_diagnostic=None,
        )
    return DenseCapabilities(
        point_source="none",
        points3d_count=0,
        has_points3d=False,
        dense_sources=(),
        dense_image_count=0,
        dense_total_pixels=0,
        dense_source_format=None,
        dense_fields=(),
        dense_time_sync_status=None,
        dense_clock_domains=(),
        dense_diagnostic=pm_diag,
    )


def dense_metadata_extra_paths(library, path: Path) -> list[Path]:
    """Return O(1) top-level dense index/dir paths for ``part=metadata`` cache keys."""
    sparse = library._directory(path)
    extra: list[Path] = []
    try:
        entries = sorted(os.scandir(sparse), key=lambda e: e.name)
    except OSError:
        return extra
    for entry in entries:
        if entry.name.lower().startswith(_DENSE_SIDE_PREFIXES):
            extra.append(Path(entry.path))
    return extra


def dense_points_extra_paths(library, path: Path) -> list[Path]:
    """Return stat dependency paths for ``part=points`` when backed by ``point_map``.

    Includes ``cameras.*``, ``images.*``, ``times.*``, ``time_meta.json``, manifests,
    manifest-referenced ``point_map`` / ``ray_grid`` files (bounded up to
    ``_MAX_STAT_MANIFEST_FILES`` entries), and the sibling ``images/`` directory
    when any point_map lacks embedded RGB.
    """
    sparse = library._directory(path)
    extra: list[Path] = []
    seen: set[str] = set()

    def add_path(p: Path) -> None:
        key = str(p)
        if key not in seen:
            seen.add(key)
            extra.append(p)

    # Point-map world reconstruction depends on cameras (PINHOLE), poses (images), and times.
    for stem in ("cameras", "images", "times"):
        for ext in ("bin", "txt"):
            add_path(sparse / f"{stem}.{ext}")
    add_path(sparse / "time_meta.json")
    add_path(sparse / "manifest.json")
    if _is_v2_dir(library, sparse):
        v2_bin = _import_optional_module("colmap4d.v2.binary")
        if v2_bin is not None:
            try:
                v2_manifest = v2_bin.read_manifest(sparse)
                for tname in ("cameras", "images", "sensors"):
                    if tname in v2_manifest.tables:
                        add_path(v2_bin.resolve_table_path(sparse, v2_manifest, tname))
            except Exception:
                pass

    try:
        for entry in sorted(os.scandir(sparse), key=lambda e: e.name):
            if entry.name.lower().startswith(_DENSE_SIDE_PREFIXES):
                add_path(Path(entry.path))
    except OSError:
        pass

    pm_sdk = _import_optional_module("colmap4d.point_map")
    rd_mod = _import_optional_module("colmap4d.ray_depth")
    load_manifest = getattr(pm_sdk, "load_point_maps_manifest", None) if pm_sdk else None
    manifest = None
    if callable(load_manifest):
        try:
            manifest = load_manifest(sparse, include_legacy=True)
        except Exception:
            manifest = None

    needs_external_rgb = True
    if manifest is not None and manifest.point_maps:
        needs_external_rgb = any(not m.has_rgb for m in manifest.point_maps.values())
        if len(manifest.point_maps) <= _MAX_STAT_MANIFEST_FILES:
            ray_grids = {}
            load_rg = getattr(rd_mod, "load_ray_grids_manifest", None) if rd_mod else None
            if callable(load_rg) and (sparse / "ray_grids.json").exists():
                try:
                    ray_grids = load_rg(sparse)
                except Exception:
                    ray_grids = {}
            for iid in sorted(manifest.point_maps):
                meta = manifest.point_maps[iid]
                p = _resolve_manifest_relpath(sparse, meta.path)
                if p is not None:
                    add_path(p)
                if meta.ray_grid_id and meta.ray_grid_id in ray_grids:
                    rg_p = _resolve_manifest_relpath(sparse, ray_grids[meta.ray_grid_id].path)
                    if rg_p is not None:
                        add_path(rg_p)

    if needs_external_rgb:
        images_root = _resolve_images_root(path, sparse)
        add_path(images_root)

    return extra


def _sample_image_rgb(
    images_root: Path,
    image_name: str,
    xs,
    ys,
    height: int,
    width: int,
    np_mod,
    *,
    pixel_domain: Any | None = None,
) -> tuple[Any, bool]:
    """Read ONLY the requested image's RGB and sample colors for ``(xs, ys)``."""
    n = len(xs)
    pil_image = _import_pil_image()
    img_path = _safe_image_file(images_root, image_name)
    if pil_image is None or img_path is None:
        return np_mod.full((n, 3), _DEFAULT_FALLBACK_RGB, dtype=np_mod.uint8), False
    try:
        with pil_image.open(img_path) as im:
            rgb_img = np_mod.asarray(im.convert("RGB"), dtype=np_mod.uint8)
    except OSError:
        return np_mod.full((n, 3), _DEFAULT_FALLBACK_RGB, dtype=np_mod.uint8), False

    img_h, img_w = int(rgb_img.shape[0]), int(rgb_img.shape[1])
    if img_h <= 0 or img_w <= 0:
        return np_mod.full((n, 3), _DEFAULT_FALLBACK_RGB, dtype=np_mod.uint8), False

    grid_to_src = (
        getattr(pixel_domain, "grid_index_to_source_colmap", None)
        if pixel_domain is not None
        else None
    )
    if callable(grid_to_src):
        src_w = int(getattr(pixel_domain, "source_width", width))
        src_h = int(getattr(pixel_domain, "source_height", height))
        mapping = getattr(pixel_domain, "mapping_to_source", None)
        is_identity = (
            img_h == height
            and img_w == width
            and src_h == height
            and src_w == width
            and mapping is not None
            and mapping.scale_x == 1.0
            and mapping.scale_y == 1.0
            and mapping.offset_x == 0.0
            and mapping.offset_y == 0.0
        )
        if is_identity:
            return rgb_img[ys, xs], True
        sx_colmap, sy_colmap = grid_to_src(xs.astype(np_mod.float64), ys.astype(np_mod.float64))
        if img_w != src_w and src_w > 0:
            sx_colmap = sx_colmap * (img_w / src_w)
        if img_h != src_h and src_h > 0:
            sy_colmap = sy_colmap * (img_h / src_h)
        rx = np_mod.clip(np_mod.floor(sx_colmap).astype(np_mod.int64), 0, img_w - 1)
        ry = np_mod.clip(np_mod.floor(sy_colmap).astype(np_mod.int64), 0, img_h - 1)
        return rgb_img[ry, rx], True

    if img_h == height and img_w == width:
        return rgb_img[ys, xs], True

    rx = np_mod.clip(
        np_mod.floor((xs.astype(np_mod.float64) + 0.5) * (img_w / width)).astype(np_mod.int64),
        0,
        img_w - 1,
    )
    ry = np_mod.clip(
        np_mod.floor((ys.astype(np_mod.float64) + 0.5) * (img_h / height)).astype(np_mod.int64),
        0,
        img_h - 1,
    )
    return rgb_img[ry, rx], True


def _low_discrepancy_order(n: int) -> list[int]:
    """Deterministic recursive-midpoint order over ``range(n)``.

    Starts with ``[0, n - 1, n // 2, ...]`` so even the very first streamed chunk
    spans the full timeline ``[t_min .. t_max]`` and camera diversity.
    """
    if n <= 0:
        return []
    if n == 1:
        return [0]
    order = [0, n - 1]
    seen = {0, n - 1}
    intervals: list[tuple[int, int]] = [(0, n - 1)]
    while intervals:
        next_intervals: list[tuple[int, int]] = []
        for lo, hi in intervals:
            if hi - lo <= 1:
                continue
            mid = (lo + hi) // 2
            if mid not in seen:
                seen.add(mid)
                order.append(mid)
            next_intervals.append((lo, mid))
            next_intervals.append((mid, hi))
        intervals = next_intervals
    return order


def _sample_disjoint_indices(total: int, used: Any | None, count: int, rng, np_mod):
    """Draw ``count`` distinct random indices from ``[0, total) \\ used``."""
    if count <= 0:
        return np_mod.empty(0, dtype=np_mod.int64)
    if used is None or len(used) == 0:
        return rng.choice(total, size=count, replace=False).astype(np_mod.int64, copy=False)
    avail = total - len(used)
    if count >= avail:
        mask = np_mod.ones(total, dtype=bool)
        mask[used] = False
        return np_mod.flatnonzero(mask).astype(np_mod.int64, copy=False)
    mask = np_mod.ones(total, dtype=bool)
    mask[used] = False
    pool = np_mod.flatnonzero(mask)
    return rng.choice(pool, size=count, replace=False).astype(np_mod.int64, copy=False)


def _pack_chunk_arrays(
    xyz_parts: list,
    rgb_parts: list,
    t_parts: list,
    *,
    start_point_id: int,
    np_mod,
) -> tuple[bytes, bytes, int, int]:
    """Vectorized binary packing of ``points3D.bin`` and ``points_t.bin`` for one chunk."""
    point_dtype = np_mod.dtype(
        [
            ("id", "<u8"),
            ("xyz", "<f8", (3,)),
            ("rgb", "u1", (3,)),
            ("error", "<f8"),
            ("track_length", "<u8"),
        ],
        align=False,
    )
    time_dtype = np_mod.dtype([("id", "<u8"), ("t_ns", "<i8")], align=False)

    if not xyz_parts:
        return _U64.pack(0), _U64.pack(0), 0, 0

    xyz_all = np_mod.concatenate(xyz_parts, axis=0)
    rgb_all = np_mod.concatenate(rgb_parts, axis=0)
    n = int(xyz_all.shape[0])
    if n == 0:
        return _U64.pack(0), _U64.pack(0), 0, 0

    ids = np_mod.arange(start_point_id, start_point_id + n, dtype="<u8")
    pts = np_mod.zeros(n, dtype=point_dtype)
    pts["id"] = ids
    pts["xyz"] = xyz_all
    pts["rgb"] = rgb_all
    points_bytes = _U64.pack(n) + pts.tobytes()

    t_chunks: list = []
    cursor = 0
    for xyz_c, t_val in zip(xyz_parts, t_parts, strict=True):
        cnt = int(xyz_c.shape[0])
        if cnt > 0 and t_val is not None:
            if isinstance(t_val, numbers.Integral):
                tc = np_mod.empty(cnt, dtype=time_dtype)
                tc["id"] = ids[cursor : cursor + cnt]
                tc["t_ns"] = int(t_val)
                t_chunks.append(tc)
            else:
                # Per-point array (e.g., mixed reservoir chunk with sentinel -2^63 for timeless)
                t_arr, has_t = t_val
                if np_mod.any(has_t):
                    sel = np_mod.flatnonzero(has_t)
                    tc = np_mod.empty(sel.size, dtype=time_dtype)
                    tc["id"] = ids[cursor + sel]
                    tc["t_ns"] = t_arr[sel]
                    t_chunks.append(tc)
        cursor += cnt

    if t_chunks:
        t_all = np_mod.concatenate(t_chunks, axis=0)
        timed_n = int(t_all.shape[0])
        times_bytes = _U64.pack(timed_n) + t_all.tobytes()
    else:
        timed_n = 0
        times_bytes = _U64.pack(0)

    return points_bytes, times_bytes, n, timed_n


def _encode_ndjson_chunk(
    *,
    chunk_index: int,
    total: int,
    shown: int,
    chunk_shown: int,
    points_bytes: bytes,
    times_bytes: bytes,
    done: bool,
    sampled_candidates: int,
    estimated_valid_total: int | None,
    seed: int,
    frames_total: int,
    color_source: str,
    time_sync_status: str,
    clock_domains: tuple[str, ...],
) -> bytes:
    payload: dict[str, Any] = {
        "format": "colmap4d",
        "part": "points",
        "point_source": "point_map",
        "chunk_index": chunk_index,
        "total": total,
        "shown": shown,
        "chunk_shown": chunk_shown,
        "sampled_candidates": sampled_candidates,
        "estimated_valid_total": estimated_valid_total,
        "seed": seed,
        "frames_total": frames_total,
        "color_source": color_source,
        "time_sync_status": time_sync_status,
        "clock_domains": list(clock_domains),
        "done": done,
        "files": [
            {"name": "points3D.bin", "base64": base64.b64encode(points_bytes).decode("ascii")},
            {"name": "points_t.bin", "base64": base64.b64encode(times_bytes).decode("ascii")},
        ],
    }
    return (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")


def _load_candidate_frames(
    library, path: Path
) -> tuple[Path, Path, Any, dict[int, Any], list[_CandidateFrame], str, tuple[str, ...]]:
    """Load O(F) manifest + COLMAP image/camera headers + authoritative point_map times."""
    sparse = library._directory(path)
    pm_sdk = _import_optional_module("colmap4d.point_map")
    if pm_sdk is None or not callable(getattr(pm_sdk, "load_point_maps_manifest", None)):
        raise RuntimeError("colmap4d.point_map unified SDK is not installed on this compute node")
    manifest = pm_sdk.load_point_maps_manifest(sparse, include_legacy=True)
    if not manifest.point_maps:
        skipped = getattr(manifest, "skipped_legacy_image_ids", None) or {}
        if skipped:
            raise ValueError(f"No compatible point_map entries: {next(iter(skipped.values()))}")
        raise FileNotFoundError(f"No point_map entries available in {sparse}")

    images_by_id: dict[int, Any] = {}
    wanted_ids = set(manifest.point_maps.keys())
    if _is_v2_dir(library, sparse):
        v2_bin = _import_optional_module("colmap4d.v2.binary")
        colmap_io = _import_optional_module("colmap4d.colmap_io")
        if v2_bin is None or colmap_io is None:
            raise RuntimeError("colmap4d.v2 SDK is not available on this compute node")
        v2_manifest = v2_bin.read_manifest(sparse)
        img_path = v2_bin.resolve_table_path(sparse, v2_manifest, "images")
        for iid, cid, name, has_pose, qvec, tvec, _time_ns in _read_v2_image_headers_fast(
            v2_bin, img_path, wanted_ids=wanted_ids
        ):
            if has_pose and qvec is not None and tvec is not None:
                images_by_id[iid] = colmap_io.Image(
                    iid,
                    name,
                    cid,
                    list(qvec),
                    list(tvec),
                    None,
                    None,
                )
    else:
        images_table = library._table(sparse, "images")
        for im in library._image_headers(images_table):
            if im.id in wanted_ids:
                images_by_id[im.id] = im
                if len(images_by_id) == len(wanted_ids):
                    break

    active_ids = set(images_by_id.keys())
    resolved_times_ns, time_sync_status, clock_domains = _resolve_model_point_map_times(
        sparse, pm_sdk, active_image_ids=active_ids
    )

    needs_cameras = any(
        m.has_depth and not m.has_xyz and m.ray_grid_id is None
        for iid, m in manifest.point_maps.items()
        if iid in images_by_id
    )
    cameras_by_id = _read_cameras_map(library, sparse) if needs_cameras else {}

    frames: list[_CandidateFrame] = []
    for iid in sorted(manifest.point_maps):
        im = images_by_id.get(iid)
        if im is None:
            continue
        meta = manifest.point_maps[iid]
        if meta.camera_id is not None and int(meta.camera_id) != int(im.camera_id):
            raise ValueError(
                f"point_map image {iid} declares camera_id={meta.camera_id} "
                f"!= COLMAP image camera_id={im.camera_id}"
            )
        if (
            meta.has_depth
            and not meta.has_xyz
            and meta.ray_grid_id is None
            and im.camera_id not in cameras_by_id
        ):
            raise ValueError(
                f"point_map image {iid} requires camera {im.camera_id} intrinsics, "
                "but camera is missing from cameras table"
            )
        h = int(meta.pixel_domain.height)
        w = int(meta.pixel_domain.width)
        t_ns = resolved_times_ns.get(iid)
        frames.append(
            _CandidateFrame(
                image_id=iid,
                camera_id=int(im.camera_id),
                image_name=im.name,
                qvec=(float(im.qvec[0]), float(im.qvec[1]), float(im.qvec[2]), float(im.qvec[3])),
                tvec=(float(im.tvec[0]), float(im.tvec[1]), float(im.tvec[2])),
                meta=meta,
                height=h,
                width=w,
                num_pixels=h * w,
                time_ns=t_ns,
            )
        )

    if not frames:
        raise FileNotFoundError(
            f"None of the indexed point_map image IDs match registered COLMAP images in {sparse}"
        )

    # Canonical spatiotemporal sort before applying low-discrepancy visitation order.
    frames.sort(key=lambda f: (f.time_ns is None, f.time_ns or 0, f.camera_id, f.image_id))
    images_root = _resolve_images_root(path, sparse)
    return sparse, images_root, pm_sdk, cameras_by_id, frames, time_sync_status, clock_domains


def _sample_single_frame(
    *,
    sparse: Path,
    images_root: Path,
    frame: _CandidateFrame,
    lin_indices,
    pm_sdk: Any,
    rd_sdk: Any,
    cameras_by_id: dict[int, Any],
    ray_grid_cache: OrderedDict[str, Any],
    np_mod,
) -> tuple[Any, Any, str]:
    """Open ONE frame (bounded memory), lift requested pixels to world XYZ + uint8 RGB."""
    if len(lin_indices) == 0:
        return (
            np_mod.empty((0, 3), dtype=np_mod.float64),
            np_mod.empty((0, 3), dtype=np_mod.uint8),
            "none",
        )

    meta = frame.meta
    rg = None
    pm = None
    cached_rg = meta.ray_grid_id is not None and meta.ray_grid_id in ray_grid_cache
    if cached_rg:
        pm = pm_sdk.read_point_map(
            sparse,
            frame.image_id,
            validate_values=False,
            mmap_mode="r",
            allow_legacy=True,
        )
        rg = ray_grid_cache[meta.ray_grid_id]
        ray_grid_cache.move_to_end(meta.ray_grid_id)
        pm_sdk.check_point_map_ray_grid_compatibility(pm.meta, rg.meta)
    else:
        pm, rg = pm_sdk.read_point_map_with_ray_grid(
            sparse,
            frame.image_id,
            validate_values=False,
            mmap_mode="r",
            allow_legacy=True,
        )
        if rg is not None and getattr(rg.meta.binding, "scope", None) == "camera":
            ray_grid_cache[rg.meta.ray_grid_id] = rg
            ray_grid_cache.move_to_end(rg.meta.ray_grid_id)
            while len(ray_grid_cache) > _MAX_RAY_GRID_CACHE:
                ray_grid_cache.popitem(last=False)

    try:
        ys = lin_indices // frame.width
        xs = lin_indices % frame.width
        uv = np_mod.stack([xs, ys], axis=-1).astype(np_mod.float64)
        cam = (
            cameras_by_id.get(frame.camera_id)
            if (meta.has_depth and meta.ray_grid_id is None)
            else None
        )
        xyz_local_raw, valid_raw, rgb_f32 = pm_sdk.sample_point_map_pixels(
            pm,
            uv,
            ray_grid=rg,
            camera=cam,
            coord_space="integer_center",
            source="auto",
            include_rgb=True,
        )
        xyz_local = np_mod.asarray(xyz_local_raw, dtype=np_mod.float64).reshape(-1, 3)
        valid = np_mod.asarray(valid_raw, dtype=bool).reshape(-1)
        valid &= np_mod.isfinite(xyz_local).all(axis=1)
        if not np_mod.any(valid):
            return (
                np_mod.empty((0, 3), dtype=np_mod.float64),
                np_mod.empty((0, 3), dtype=np_mod.uint8),
                "none",
            )

        xyz_valid = xyz_local[valid]
        xs_valid = xs[valid]
        ys_valid = ys[valid]

        xyz_world = np_mod.asarray(
            rd_sdk.local_xyz_to_world_xyz(xyz_valid, frame.qvec, frame.tvec),
            dtype=np_mod.float64,
        )
        finite_w = np_mod.isfinite(xyz_world).all(axis=1)
        if not np_mod.all(finite_w):
            xyz_world = xyz_world[finite_w]
            xs_valid = xs_valid[finite_w]
            ys_valid = ys_valid[finite_w]
        if xyz_world.shape[0] == 0:
            return (
                np_mod.empty((0, 3), dtype=np_mod.float64),
                np_mod.empty((0, 3), dtype=np_mod.uint8),
                "none",
            )

        if rgb_f32 is not None:
            rgb_sel = np_mod.asarray(rgb_f32, dtype=np_mod.float32)[valid]
            if not np_mod.all(finite_w):
                rgb_sel = rgb_sel[finite_w]
            rgb_u8 = np_mod.rint(
                np_mod.clip(np_mod.where(np_mod.isfinite(rgb_sel), rgb_sel, 0.0), 0.0, 1.0) * 255.0
            ).astype(np_mod.uint8)
            color_kind = "point_map"
        else:
            rgb_u8, matched = _sample_image_rgb(
                images_root,
                frame.image_name,
                xs_valid,
                ys_valid,
                frame.height,
                frame.width,
                np_mod,
                pixel_domain=pm.meta.pixel_domain,
            )
            color_kind = "images" if matched else "fallback"

        return xyz_world, rgb_u8, color_kind
    finally:
        pm.close()


class _BoundedReservoir:
    """Exact Algorithm-R uniform reservoir capped strictly at ``capacity`` points."""

    def __init__(self, capacity: int, rng, np_mod) -> None:
        self.capacity = capacity
        self.rng = rng
        self.np = np_mod
        self.seen = 0
        self.filled = 0
        self.xyz = np_mod.empty((capacity, 3), dtype=np_mod.float64)
        self.rgb = np_mod.empty((capacity, 3), dtype=np_mod.uint8)
        self.t_ns = np_mod.zeros(capacity, dtype=np_mod.int64)
        self.has_t = np_mod.zeros(capacity, dtype=bool)

    def add_batch(self, xyz_b, rgb_b, t_ns: int | None) -> None:
        n = int(xyz_b.shape[0])
        if n == 0 or self.capacity <= 0:
            return
        cursor = 0
        if self.filled < self.capacity:
            take = min(self.capacity - self.filled, n)
            sl = slice(self.filled, self.filled + take)
            self.xyz[sl] = xyz_b[:take]
            self.rgb[sl] = rgb_b[:take]
            if t_ns is not None:
                self.t_ns[sl] = int(t_ns)
                self.has_t[sl] = True
            else:
                self.has_t[sl] = False
            self.filled += take
            self.seen += take
            cursor = take

        if cursor >= n:
            return

        rem = n - cursor
        # Vectorized Algorithm R over indices [seen + 1, seen + rem].
        ranks = self.np.arange(self.seen + 1, self.seen + rem + 1, dtype=self.np.int64)
        draws = self.rng.integers(0, ranks)
        keep_mask = draws < self.capacity
        if self.np.any(keep_mask):
            rel_idx = self.np.flatnonzero(keep_mask)
            slots = draws[rel_idx]
            src_idx = cursor + rel_idx
            # Sequential write preserves exact Algorithm R semantics if two draws hit the same slot.
            for slot, si in zip(slots.tolist(), src_idx.tolist(), strict=True):
                self.xyz[slot] = xyz_b[si]
                self.rgb[slot] = rgb_b[si]
                if t_ns is not None:
                    self.t_ns[slot] = int(t_ns)
                    self.has_t[slot] = True
                else:
                    self.has_t[slot] = False
        self.seen += rem


def _summarize_color_source(kinds: set[str]) -> str:
    kinds.discard("none")
    if not kinds:
        return "fallback"
    if len(kinds) == 1:
        return next(iter(kinds))
    if kinds == {"point_map", "images"}:
        return "mixed"
    return "partial"


def iter_streamed_point_map_chunks(
    library,
    path: Path,
    *,
    budget: int = 200_000,
    offset: int = 0,
    limit: int | None = None,
    chunk_size: int = 20_000,
    cancel_event: threading.Event,
    seed: int = 0,
) -> Iterator[bytes]:
    """Stream globally randomly subsampled ``point_map`` NDJSON chunks in bounded memory."""
    np = _import_numpy()
    rd_sdk = _import_optional_module("colmap4d.ray_depth")
    if rd_sdk is None or not callable(getattr(rd_sdk, "local_xyz_to_world_xyz", None)):
        raise RuntimeError("colmap4d.ray_depth.local_xyz_to_world_xyz is unavailable")

    sparse, images_root, pm_sdk, cameras_by_id, frames, time_sync_status, clock_domains = (
        _load_candidate_frames(library, path)
    )
    counts = np.array([f.num_pixels for f in frames], dtype=np.int64)
    total_raw_pixels = int(counts.sum())
    target_budget = min(limit if limit is not None else budget, total_raw_pixels)
    if offset >= total_raw_pixels or target_budget <= 0:
        yield _encode_ndjson_chunk(
            chunk_index=0,
            total=total_raw_pixels,
            shown=0,
            chunk_shown=0,
            points_bytes=_U64.pack(0),
            times_bytes=_U64.pack(0),
            done=True,
            sampled_candidates=0,
            estimated_valid_total=0,
            seed=seed,
            frames_total=len(frames),
            color_source="fallback",
            time_sync_status=time_sync_status,
            clock_domains=clock_domains,
        )
        return

    rng = np.random.default_rng(seed)
    visit_order = _low_discrepancy_order(len(frames))
    ray_grid_cache: OrderedDict[str, Any] = OrderedDict()

    first_limit = min(_FIRST_CHUNK_CAP, chunk_size) if target_budget > chunk_size else chunk_size

    def chunk_cap(idx: int) -> int:
        return first_limit if idx == 0 else chunk_size

    remaining_counts = counts.copy()
    used_indices: dict[int, Any] = {}
    sampled_candidates = 0
    valid_candidates_seen = 0
    color_kinds: set[str] = set()

    # Streaming chunk buffer (we defer marking `done=True` until sampling completes).
    buf_xyz: list = []
    buf_rgb: list = []
    buf_t: list = []
    buf_len = 0
    chunk_index = 0
    shown_total = 0
    next_pid = 1

    def estimate_valid_total() -> int | None:
        if sampled_candidates <= 0:
            return None
        return round(total_raw_pixels * (valid_candidates_seen / sampled_candidates))

    def flush_chunk(*, done: bool) -> bytes:
        nonlocal buf_xyz, buf_rgb, buf_t, buf_len, chunk_index, shown_total, next_pid
        points_bytes, times_bytes, n, _timed_n = _pack_chunk_arrays(
            buf_xyz, buf_rgb, buf_t, start_point_id=next_pid, np_mod=np
        )
        shown_total += n
        next_pid += n
        out = _encode_ndjson_chunk(
            chunk_index=chunk_index,
            total=total_raw_pixels,
            shown=shown_total,
            chunk_shown=n,
            points_bytes=points_bytes,
            times_bytes=times_bytes,
            done=done,
            sampled_candidates=sampled_candidates,
            estimated_valid_total=estimate_valid_total(),
            seed=seed,
            frames_total=len(frames),
            color_source=_summarize_color_source(set(color_kinds)),
            time_sync_status=time_sync_status,
            clock_domains=clock_domains,
        )
        chunk_index += 1
        buf_xyz = []
        buf_rgb = []
        buf_t = []
        buf_len = 0
        return out

    # --- Round 1: M_1 = target_budget (cannot overshoot target_budget -> stream immediately!) ---
    m1 = target_budget
    per_frame_1 = rng.multivariate_hypergeometric(remaining_counts, m1)
    for fi in visit_order:
        if cancel_event.is_set():
            return
        k = int(per_frame_1[fi])
        if k <= 0:
            continue
        frame = frames[fi]
        lin = _sample_disjoint_indices(frame.num_pixels, None, k, rng, np)
        used_indices[fi] = lin.astype(np.uint32, copy=False)
        remaining_counts[fi] -= k
        sampled_candidates += k

        xyz_w, rgb_u8, ckind = _sample_single_frame(
            sparse=sparse,
            images_root=images_root,
            frame=frame,
            lin_indices=lin,
            pm_sdk=pm_sdk,
            rd_sdk=rd_sdk,
            cameras_by_id=cameras_by_id,
            ray_grid_cache=ray_grid_cache,
            np_mod=np,
        )
        color_kinds.add(ckind)
        n_valid = int(xyz_w.shape[0])
        if n_valid == 0:
            continue
        valid_candidates_seen += n_valid
        buf_xyz.append(xyz_w)
        buf_rgb.append(rgb_u8)
        buf_t.append(frame.time_ns)
        buf_len += n_valid

        # Only emit immediately if we haven't reached final completion yet; hold the
        # tail so the final emitted chunk cleanly carries done=True.
        while buf_len >= chunk_cap(chunk_index) and (shown_total + buf_len) < target_budget:
            # Slice off exact cap if needed or emit current buffer when strictly < target_budget.
            yield flush_chunk(done=False)

    kept_r1 = shown_total + buf_len
    remaining_total = int(remaining_counts.sum())

    # --- Round 2 (Refill): ONLY if invalid pixels left kept_r1 < target_budget ---
    if kept_r1 < target_budget and remaining_total > 0 and not cancel_event.is_set():
        # Flush any buffered Round 1 points before starting refill so UI stays responsive.
        if buf_len > 0:
            yield flush_chunk(done=False)

        need = target_budget - shown_total
        valid_rate = (valid_candidates_seen / sampled_candidates) if sampled_candidates > 0 else 0.0
        est_rate = max(valid_rate, 0.02) if valid_rate > 0.0 else 0.1
        max_refill_draws = max(target_budget * 4, _MAX_REFILL_DRAWS_FLOOR)
        m2 = min(remaining_total, max_refill_draws, max(need, math.ceil(need / est_rate * 1.08)))

        per_frame_2 = rng.multivariate_hypergeometric(remaining_counts, m2)
        reservoir = _BoundedReservoir(need, rng, np)

        for fi in visit_order:
            if cancel_event.is_set():
                return
            k = int(per_frame_2[fi])
            if k <= 0:
                continue
            frame = frames[fi]
            lin = _sample_disjoint_indices(frame.num_pixels, used_indices.get(fi), k, rng, np)
            remaining_counts[fi] -= k
            sampled_candidates += k

            xyz_w, rgb_u8, ckind = _sample_single_frame(
                sparse=sparse,
                images_root=images_root,
                frame=frame,
                lin_indices=lin,
                pm_sdk=pm_sdk,
                rd_sdk=rd_sdk,
                cameras_by_id=cameras_by_id,
                ray_grid_cache=ray_grid_cache,
                np_mod=np,
            )
            color_kinds.add(ckind)
            n_valid = int(xyz_w.shape[0])
            if n_valid == 0:
                continue
            valid_candidates_seen += n_valid
            reservoir.add_batch(xyz_w, rgb_u8, frame.time_ns)

        if cancel_event.is_set():
            return

        if reservoir.filled > 0:
            r_xyz = reservoir.xyz[: reservoir.filled]
            r_rgb = reservoir.rgb[: reservoir.filled]
            r_t = reservoir.t_ns[: reservoir.filled]
            r_has_t = reservoir.has_t[: reservoir.filled]
            pos = 0
            while pos < reservoir.filled:
                cap = chunk_cap(chunk_index)
                end = min(pos + cap, reservoir.filled)
                is_last = end == reservoir.filled
                buf_xyz = [r_xyz[pos:end]]
                buf_rgb = [r_rgb[pos:end]]
                buf_t = [(r_t[pos:end], r_has_t[pos:end])]
                buf_len = end - pos
                yield flush_chunk(done=is_last)
                pos = end
            return

    if cancel_event.is_set():
        return

    # Emit remaining buffer (or empty terminal chunk if 0 valid points overall) with done=True.
    yield flush_chunk(done=True)


def build_point_map_preview_json(
    library,
    path: Path,
    *,
    budget: int = 200_000,
    offset: int = 0,
    limit: int | None = None,
    seed: int = 0,
) -> dict[str, Any]:
    """Non-streaming ``part=points`` JSON fallback sharing the exact same global sampler."""
    cancel = threading.Event()
    chunks = [
        json.loads(line)
        for line in iter_streamed_point_map_chunks(
            library,
            path,
            budget=budget,
            offset=offset,
            limit=limit,
            chunk_size=max(budget, 200_000),
            cancel_event=cancel,
            seed=seed,
        )
    ]
    if not chunks:
        return {
            "files": [
                {"name": "points3D.bin", "base64": base64.b64encode(_U64.pack(0)).decode("ascii")},
                {"name": "points_t.bin", "base64": base64.b64encode(_U64.pack(0)).decode("ascii")},
            ],
            "total": 0,
            "shown": 0,
            "image_names": [],
            "estimated": False,
            "camera_bounds": None,
            "next_offset": None,
            "point_source": "point_map",
        }
    if len(chunks) == 1:
        c = chunks[0]
        return {
            "files": c["files"],
            "total": c["total"],
            "shown": c["shown"],
            "image_names": [],
            "estimated": False,
            "camera_bounds": None,
            "next_offset": None,
            "point_source": "point_map",
            "sampled_candidates": c["sampled_candidates"],
            "estimated_valid_total": c["estimated_valid_total"],
            "seed": c["seed"],
            "frames_total": c["frames_total"],
            "color_source": c["color_source"],
            "time_sync_status": c["time_sync_status"],
            "clock_domains": c["clock_domains"],
        }

    # Merge multiple chunks cleanly (happens when Round 2 refill ran).
    p3d_bodies: list[bytes] = []
    pt_bodies: list[bytes] = []
    p3d_count = 0
    pt_count = 0
    for c in chunks:
        for f in c["files"]:
            raw = base64.b64decode(f["base64"])
            if f["name"] == "points3D.bin":
                cnt = _U64.unpack_from(raw, 0)[0]
                p3d_count += cnt
                p3d_bodies.append(raw[8:])
            elif f["name"] == "points_t.bin":
                cnt = _U64.unpack_from(raw, 0)[0]
                pt_count += cnt
                pt_bodies.append(raw[8:])
    last = chunks[-1]
    return {
        "files": [
            {
                "name": "points3D.bin",
                "base64": base64.b64encode(_U64.pack(p3d_count) + b"".join(p3d_bodies)).decode(
                    "ascii"
                ),
            },
            {
                "name": "points_t.bin",
                "base64": base64.b64encode(_U64.pack(pt_count) + b"".join(pt_bodies)).decode(
                    "ascii"
                ),
            },
        ],
        "total": last["total"],
        "shown": p3d_count,
        "image_names": [],
        "estimated": False,
        "camera_bounds": None,
        "next_offset": None,
        "point_source": "point_map",
        "sampled_candidates": last["sampled_candidates"],
        "estimated_valid_total": last["estimated_valid_total"],
        "seed": last["seed"],
        "frames_total": last["frames_total"],
        "color_source": last["color_source"],
        "time_sync_status": last["time_sync_status"],
        "clock_domains": last["clock_domains"],
    }
