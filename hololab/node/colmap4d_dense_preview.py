"""Bounded, per-frame dense point reconstruction adapter for COLMAP4D previews.

Supports:
1. ``colmap4d.ray_depth`` (per-image ``ray_grid + depth_map`` via SDK
   ``read_image_ray_depth`` + ``lift_pixels_local_xyz``).
2. Legacy ``colmap4d.point_map`` v0 sidecar (``point_maps.json`` +
   ``point_maps/<IMAGE_ID>.npy`` via SDK ``load_point_map(..., mmap_mode="r")``).

All format parsing and pixel lifting are delegated to the ``colmap4d`` SDK.
This adapter enforces bounded memory (one image decoded at a time, capped
image count and point budget), world-frame pose transformation, single-image
RGB sampling with safe fallback, truthful timestamps (never fabricating sync),
O(1) cache dependency fingerprinting, and actionable diagnostics.
"""

from __future__ import annotations

import base64
import hashlib
import math
import os
import struct
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any, Literal

_U64 = struct.Struct("<Q")
_MAX_FRAME_IMAGE_IDS = 32
_MAX_FRAME_POINTS = 200_000
_DEFAULT_FALLBACK_RGB = (200, 200, 200)

_DENSE_SIDE_PREFIXES = ("ray_grid", "ray_depth", "depth_map", "point_map")
_DENSE_FILE_EXTS = (
    ".c4ray",
    ".c4dep",
    ".npy",
    ".npz",
    ".png",
    ".tif",
    ".tiff",
    ".exr",
    ".bin",
    ".json",
)

DenseSourceKind = Literal["ray_grid_depth", "point_map", "none"]


@dataclass(frozen=True)
class DenseCapabilities:
    """Detected point-cloud sources for a COLMAP4D model directory."""

    point_source: Literal["points3d", "ray_grid_depth", "point_map", "none"]
    points3d_count: int | None
    has_points3d: bool
    dense_sources: tuple[str, ...]
    dense_image_count: int | None
    dense_diagnostic: str | None = None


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
            "NumPy is required on the compute node for dense COLMAP4D frame previews"
        ) from exc
    return np


def _import_pil_image():
    try:
        from PIL import Image
    except ImportError:
        return None
    return Image


def dense_library_sources() -> tuple[tuple[str, str], ...]:
    """Return ``(resolved_path, sha256)`` tuples for dense preview code + SDK modules.

    Included in ``FormatPreviewCache`` identity so any change to this adapter or
    the installed ``colmap4d.ray_depth`` / ``colmap4d.point_map`` SDK invalidates
    stale cache entries automatically.
    """
    paths: list[Path] = [Path(__file__)]
    for mod_name in ("colmap4d.ray_depth", "colmap4d.point_map"):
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
    """Return a validated regular image file inside ``images_root``, rejecting symlinks/escapes."""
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


def _first_image_id(library, sparse: Path) -> int | None:
    images_table = library._table(sparse, "images", optional=True)
    if images_table is None:
        return None
    first = next(library._image_headers(images_table), None)
    return int(first.id) if first is not None else None


def _has_points3d_fast(library, sparse: Path) -> tuple[bool, int | None]:
    """O(1) check for non-empty ``points3D`` without scanning huge TXT files."""
    table = library._table(sparse, "points3D", optional=True)
    if table is None:
        return False, 0
    if table.suffix == ".bin":
        count = library._point_count(table)
        return count > 0, count
    # For TXT, peek only the first non-comment row to stay O(1).
    first_row = next(library._text_rows(table), None)
    if first_row is None:
        return False, 0
    return True, None


def _dir_has_ray_depth_markers(sparse: Path) -> bool:
    """Fast O(1) top-level check for ray_grid/depth_map sidecar files on disk."""
    try:
        for entry in os.scandir(sparse):
            name = entry.name.lower()
            if name.startswith(("ray_grid", "ray_depth", "depth_map")):
                return True
    except OSError:
        return False
    return False


def _probe_ray_depth(library, sparse: Path) -> tuple[bool, int | None, str | None]:
    """Probe whether ``sparse`` has readable ``ray_grid + depth_map`` via SDK.

    Uses zero-dep ``colmap4d.ray_depth.load_ray_depth_manifests`` when available so
    ``part=metadata`` stays O(1) without decoding binary ``.c4ray``/``.c4dep`` arrays.
    Returns ``(available, indexed_count_or_None, diagnostic_error_or_None)``.
    """
    rd = _import_optional_module("colmap4d.ray_depth")
    if rd is None:
        if _dir_has_ray_depth_markers(sparse):
            return (
                False,
                None,
                "Model contains ray_grid/depth_map data, but colmap4d.ray_depth SDK is not "
                "installed on this compute node",
            )
        return False, None, None

    load_manifests = getattr(rd, "load_ray_depth_manifests", None)
    if callable(load_manifests):
        ray_json_name = getattr(rd, "RAY_GRIDS_JSON", "ray_grids.json")
        dep_json_name = getattr(rd, "DEPTH_MAPS_JSON", "depth_maps.json")
        has_ray_json = (sparse / ray_json_name).exists()
        has_dep_json = (sparse / dep_json_name).exists()
        if not has_ray_json and not has_dep_json:
            return False, None, None
        try:
            manifests = load_manifests(sparse)
        except Exception as exc:
            return False, None, f"Invalid {ray_json_name}/{dep_json_name}: {exc}"
        depth_maps = getattr(manifests, "depth_maps", {}) or {}
        ray_grids = getattr(manifests, "ray_grids", {}) or {}
        if not depth_maps:
            return False, 0, None
        ref_grids = {meta.ray_grid_id for meta in depth_maps.values()}
        missing_grids = sorted(rg_id for rg_id in ref_grids if rg_id not in ray_grids)
        if len(missing_grids) == len(ref_grids):
            return (
                False,
                len(depth_maps),
                f"{dep_json_name} references missing ray_grid_id(s) {missing_grids[:3]} "
                f"in {ray_json_name}",
            )
        return True, len(depth_maps), None

    # Fallback probe for minimal stubs exposing only read_image_ray_depth(model_dir, image_id).
    read_fn = getattr(rd, "read_image_ray_depth", None)
    if not callable(read_fn):
        return (
            False,
            None,
            "colmap4d.ray_depth is installed but missing read_image_ray_depth",
        )
    sample_id = _first_image_id(library, sparse)
    if sample_id is None:
        return False, 0, None
    try:
        res = read_fn(sparse, sample_id)
    except (FileNotFoundError, KeyError):
        return False, None, None
    except Exception as exc:
        if _dir_has_ray_depth_markers(sparse):
            return False, None, f"Failed to read ray_grid/depth_map for image {sample_id}: {exc}"
        return False, None, None
    if res is None:
        return False, None, None
    if isinstance(res, tuple) and len(res) >= 2 and res[0] is not None and res[1] is not None:
        return True, None, None
    return False, None, None


def _probe_point_map(sparse: Path) -> tuple[bool, int | None, str | None]:
    """Probe whether ``sparse`` has legacy ``point_maps.json`` via ``colmap4d.point_map``."""
    index_path = sparse / "point_maps.json"
    if not index_path.exists():
        return False, None, None
    pm = _import_optional_module("colmap4d.point_map")
    if pm is None:
        return (
            False,
            None,
            "Model contains point_maps.json, but colmap4d.point_map SDK is not installed "
            "on this compute node",
        )
    try:
        index = pm.read_point_map_index(sparse)
    except Exception as exc:
        return False, None, f"Invalid point_maps.json: {exc}"
    images = index.get("images") if isinstance(index, dict) else None
    if isinstance(images, dict) and len(images) > 0:
        return True, len(images), None
    return False, 0, None


def detect_dense_capabilities(library, path: Path) -> DenseCapabilities:
    """Detect active 3D point source without reading dense payload bodies."""
    sparse = library._directory(path)
    has_p3d, p3d_count = _has_points3d_fast(library, sparse)
    has_rd, rd_count, rd_diag = _probe_ray_depth(library, sparse)
    has_pm, pm_count, pm_diag = _probe_point_map(sparse)

    dense_sources: list[str] = []
    if has_rd:
        dense_sources.append("ray_grid_depth")
    if has_pm:
        dense_sources.append("point_map")

    if has_p3d:
        return DenseCapabilities(
            point_source="points3d",
            points3d_count=p3d_count,
            has_points3d=True,
            dense_sources=tuple(dense_sources),
            dense_image_count=rd_count if has_rd else pm_count,
            dense_diagnostic=None,
        )
    if has_rd:
        return DenseCapabilities(
            point_source="ray_grid_depth",
            points3d_count=0,
            has_points3d=False,
            dense_sources=tuple(dense_sources),
            dense_image_count=rd_count,
            dense_diagnostic=None,
        )
    if has_pm:
        return DenseCapabilities(
            point_source="point_map",
            points3d_count=0,
            has_points3d=False,
            dense_sources=tuple(dense_sources),
            dense_image_count=pm_count,
            dense_diagnostic=rd_diag,
        )
    return DenseCapabilities(
        point_source="none",
        points3d_count=0,
        has_points3d=False,
        dense_sources=(),
        dense_image_count=0,
        dense_diagnostic=rd_diag or pm_diag,
    )


def _qvec_to_rotmat(qvec: list[float], np_mod):
    """Convert COLMAP world-to-camera quaternion ``[qw, qx, qy, qz]`` to 3x3 ``R_cw``."""
    q = np_mod.asarray(qvec, dtype=np_mod.float64)
    if q.shape != (4,) or not np_mod.isfinite(q).all():
        raise ValueError(f"Invalid non-finite camera quaternion: {qvec!r}")
    norm = float(np_mod.linalg.norm(q))
    if not math.isfinite(norm) or norm <= 0.0:
        raise ValueError(f"Zero-norm camera quaternion: {qvec!r}")
    w, x, y, z = (q / norm).tolist()
    return np_mod.array(
        [
            [1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - w * z), 2.0 * (x * z + w * y)],
            [2.0 * (x * y + w * z), 1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - w * x)],
            [2.0 * (x * z - w * y), 2.0 * (y * z + w * x), 1.0 - 2.0 * (x * x + y * y)],
        ],
        dtype=np_mod.float64,
    )


def _camera_local_to_world(xyz_cam, qvec: list[float], tvec: list[float], np_mod):
    """Transform camera-local points ``(N, 3)`` to world coordinates using ``(qvec, tvec)``.

    COLMAP stores world-to-camera ``P_cam = R_cw @ P_world + t_cw``, so
    ``P_world = R_cw^T @ (P_cam - t_cw) = (P_cam - t_cw) @ R_cw`` for row vectors.
    """
    t = np_mod.asarray(tvec, dtype=np_mod.float64)
    if t.shape != (3,) or not np_mod.isfinite(t).all():
        raise ValueError(f"Invalid non-finite camera translation: {tvec!r}")
    r_cw = _qvec_to_rotmat(qvec, np_mod)
    return (xyz_cam - t) @ r_cw


def _depth_hw(depth: Any) -> tuple[int, int]:
    """Extract ``(height, width)`` from a ``DepthMap`` or raw depth array."""
    meta = getattr(depth, "meta", None)
    pixel_domain = getattr(meta, "pixel_domain", None) if meta is not None else None
    if pixel_domain is not None:
        ph = getattr(pixel_domain, "height", None)
        pw = getattr(pixel_domain, "width", None)
        if isinstance(ph, int) and isinstance(pw, int) and ph > 0 and pw > 0:
            return ph, pw
    shape = getattr(depth, "shape", None)
    if isinstance(shape, tuple) and len(shape) >= 2:
        h, w = int(shape[0]), int(shape[1])
        if h > 0 and w > 0:
            return h, w
    height = getattr(depth, "height", None)
    width = getattr(depth, "width", None)
    if isinstance(height, int) and isinstance(width, int) and height > 0 and width > 0:
        return height, width
    for attr in ("values", "depth", "data", "array"):
        inner = getattr(depth, attr, None)
        if inner is not None and inner is not depth:
            return _depth_hw(inner)
    raise ValueError(
        f"Cannot determine (H, W) dimensions from depth object: {type(depth).__name__}"
    )


def _sample_grid_indices(height: int, width: int, step: int, np_mod):
    """Return flattened integer-center pixel indices ``(xs, ys)`` at spacing ``step``."""
    ys = np_mod.arange(0, height, step, dtype=np_mod.int64)
    xs = np_mod.arange(0, width, step, dtype=np_mod.int64)
    gy, gx = np_mod.meshgrid(ys, xs, indexing="ij")
    return gx.reshape(-1), gy.reshape(-1)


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
    """Read only the requested image's RGB and sample colors for ``(xs, ys)``.

    Honors ``pixel_domain.grid_index_to_source_colmap`` when present (covering
    cropped and resized grids accurately). Falls back cleanly to a neutral gray
    when the image file or Pillow is unavailable.
    """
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

    # Map depth/point-map pixel centers proportionally onto differing RGB resolution.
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


def _close_memmap(arr, np_mod) -> None:
    if isinstance(arr, np_mod.memmap):
        mm = getattr(arr, "_mmap", None)
        if mm is not None:
            mm.close()


def _pack_points_and_times(xyz_list: list, rgb_list: list, time_list: list[int | None], np_mod):
    """Vectorized binary packing of standard COLMAP ``points3D.bin`` and ``points_t.bin``."""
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

    if not xyz_list:
        return _U64.pack(0), _U64.pack(0), 0, 0

    xyz_all = np_mod.concatenate(xyz_list, axis=0)
    rgb_all = np_mod.concatenate(rgb_list, axis=0)
    total = int(xyz_all.shape[0])
    if total == 0:
        return _U64.pack(0), _U64.pack(0), 0, 0

    ids = np_mod.arange(1, total + 1, dtype="<u8")
    pts = np_mod.zeros(total, dtype=point_dtype)
    pts["id"] = ids
    pts["xyz"] = xyz_all
    pts["rgb"] = rgb_all
    points_bytes = _U64.pack(total) + pts.tobytes()

    timed_chunks: list = []
    cursor = 0
    for xyz_chunk, t_ns in zip(xyz_list, time_list, strict=True):
        cnt = int(xyz_chunk.shape[0])
        if t_ns is not None and cnt > 0:
            chunk = np_mod.empty(cnt, dtype=time_dtype)
            chunk["id"] = ids[cursor : cursor + cnt]
            chunk["t_ns"] = int(t_ns)
            timed_chunks.append(chunk)
        cursor += cnt

    if timed_chunks:
        times_all = np_mod.concatenate(timed_chunks, axis=0)
        timed_count = int(times_all.shape[0])
        times_bytes = _U64.pack(timed_count) + times_all.tobytes()
    else:
        timed_count = 0
        times_bytes = _U64.pack(0)

    return points_bytes, times_bytes, total, timed_count


def _select_images(library, sparse: Path, requested_ids: list[int]) -> dict[int, Any]:
    """Read ONLY headers for the requested image IDs via streaming scan."""
    wanted = set(requested_ids)
    found: dict[int, Any] = {}
    images_table = library._table(sparse, "images")
    for im in library._image_headers(images_table):
        if im.id in wanted:
            found[im.id] = im
            if len(found) == len(wanted):
                break
    return found


def parse_image_ids_param(raw: str) -> list[int]:
    """Validate and deduplicate comma-separated uint32 ``image_ids`` query param."""
    tokens = [tok.strip() for tok in raw.split(",") if tok.strip()]
    if not tokens:
        raise ValueError("image_ids must contain at least one image ID")
    if len(tokens) > _MAX_FRAME_IMAGE_IDS:
        raise ValueError(
            f"image_ids exceeds bounded per-frame limit ({_MAX_FRAME_IMAGE_IDS}); "
            "request one timestamp group at a time"
        )
    out: list[int] = []
    seen: set[int] = set()
    for tok in tokens:
        if not tok.isdigit():
            raise ValueError(f"Invalid image_id {tok!r}; expected non-negative integer")
        val = int(tok)
        if val > 0xFFFFFFFF:
            raise ValueError(f"image_id out of uint32 range: {val}")
        if val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _resolve_manifest_relpath(sparse: Path, relpath: str) -> Path | None:
    """Resolve a manifest-declared relative path strictly within ``sparse``."""
    if not relpath or relpath.startswith("/") or "\\" in relpath:
        return None
    parts = relpath.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return sparse.joinpath(*parts)


def dense_frame_extra_paths(
    library,
    path: Path,
    image_ids: tuple[int, ...],
) -> list[Path]:
    """Return O(1) stat paths for cache fingerprinting a per-frame dense request.

    Never walks full 300-frame directories: stats only top-level dense indices/dirs
    in ``sparse``, the exact manifest-referenced ``.c4dep``/``.c4ray`` files (via
    ``load_ray_depth_manifests``) plus legacy ``point_maps/<id>.npy`` files, and
    the specific requested single RGB image files.
    """
    sparse = library._directory(path)
    extra: list[Path] = []
    seen_paths: set[str] = set()
    dense_dirs: list[Path] = []

    def add_path(p: Path) -> None:
        key = str(p)
        if key not in seen_paths:
            seen_paths.add(key)
            extra.append(p)

    try:
        entries = sorted(os.scandir(sparse), key=lambda e: e.name)
    except OSError:
        return extra

    for entry in entries:
        lower = entry.name.lower()
        p = Path(entry.path)
        if any(lower.startswith(pref) for pref in _DENSE_SIDE_PREFIXES):
            add_path(p)
            if entry.is_dir(follow_symlinks=False):
                dense_dirs.append(p)

    # Exact manifest-driven paths for colmap4d.ray_depth (.c4dep and .c4ray).
    rd_mod = _import_optional_module("colmap4d.ray_depth")
    load_manifests = getattr(rd_mod, "load_ray_depth_manifests", None) if rd_mod else None
    if callable(load_manifests):
        ray_json = sparse / getattr(rd_mod, "RAY_GRIDS_JSON", "ray_grids.json")
        dep_json = sparse / getattr(rd_mod, "DEPTH_MAPS_JSON", "depth_maps.json")
        add_path(ray_json)
        add_path(dep_json)
        if ray_json.exists() or dep_json.exists():
            try:
                manifests = load_manifests(sparse)
            except Exception:
                manifests = None
            if manifests is not None:
                for iid in image_ids:
                    dep_meta = manifests.depth_maps.get(iid)
                    if dep_meta is not None:
                        dep_path = _resolve_manifest_relpath(sparse, dep_meta.path)
                        if dep_path is not None:
                            add_path(dep_path)
                        rg_meta = manifests.ray_grids.get(dep_meta.ray_grid_id)
                        if rg_meta is not None:
                            rg_path = _resolve_manifest_relpath(sparse, rg_meta.path)
                            if rg_path is not None:
                                add_path(rg_path)

    # Include per-image and per-camera candidate files inside dense subdirectories
    # (covers legacy point_maps/<id>.npy and custom layouts).
    selected = _select_images(library, sparse, list(image_ids))
    images_root = _resolve_images_root(path, sparse)
    id_stems: list[str] = []
    seen_stems: set[str] = set()
    for iid in image_ids:
        for stem in (
            str(iid),
            f"image_{iid}",
            str(selected[iid].camera_id) if iid in selected else None,
        ):
            if stem is not None and stem not in seen_stems:
                seen_stems.add(stem)
                id_stems.append(stem)

    for d in dense_dirs:
        for stem in id_stems:
            for ext in _DENSE_FILE_EXTS:
                cand = d / f"{stem}{ext}"
                if cand.exists() or cand.is_symlink():
                    add_path(cand)

    # Include ONLY the requested images' RGB files.
    for iid in image_ids:
        im = selected.get(iid)
        if im is not None:
            rgb_path = _safe_image_file(images_root, im.name)
            add_path(rgb_path if rgb_path is not None else (images_root / im.name))

    return extra


def dense_metadata_extra_paths(library, path: Path) -> list[Path]:
    """Return O(1) top-level dense index/dir paths for ``part=metadata`` cache keys."""
    sparse = library._directory(path)
    extra: list[Path] = []
    try:
        entries = sorted(os.scandir(sparse), key=lambda e: e.name)
    except OSError:
        return extra
    for entry in entries:
        lower = entry.name.lower()
        if any(lower.startswith(pref) for pref in _DENSE_SIDE_PREFIXES):
            extra.append(Path(entry.path))
    return extra


def build_dense_frame_preview(
    library,
    path: Path,
    *,
    image_ids: list[int],
    max_points: int = 50_000,
    stride: int | None = None,
    source: Literal["auto", "ray_grid_depth", "point_map"] = "auto",
) -> dict[str, Any]:
    """Reconstruct world-space colored timed points for a bounded set of images.

    Reads at most one image's dense depth/point map and RGB image at a time,
    transforming camera-local XYZ into COLMAP world coordinates via ``images.*``
    and attaching true ``times.*`` timestamps without ever fabricating sync.
    """
    if not image_ids:
        raise ValueError("image_ids must not be empty")
    if len(image_ids) > _MAX_FRAME_IMAGE_IDS:
        raise ValueError(f"Too many image_ids ({len(image_ids)} > {_MAX_FRAME_IMAGE_IDS})")
    if max_points < 1 or max_points > _MAX_FRAME_POINTS:
        raise ValueError(f"max_points must be within [1, {_MAX_FRAME_POINTS}]")
    if stride is not None and (stride < 1 or stride > 64):
        raise ValueError("stride must be within [1, 64]")

    np = _import_numpy()
    sparse = library._directory(path)
    selected = _select_images(library, sparse, image_ids)
    missing_images = [iid for iid in image_ids if iid not in selected]
    if missing_images:
        raise FileNotFoundError(
            f"Image ID(s) not found in COLMAP images table: {missing_images[:5]}"
        )

    times_table = library._table(sparse, "times", optional=True)
    times_by_id = library._selected_times(times_table, set(image_ids), point=False)
    images_root = _resolve_images_root(path, sparse)

    # Resolve effective dense source without probing unrelated image IDs.
    rd_mod = _import_optional_module("colmap4d.ray_depth")
    pm_mod = _import_optional_module("colmap4d.point_map")
    prefetched_rd: dict[int, tuple[Any, Any]] = {}

    if source == "ray_grid_depth":
        if rd_mod is None:
            raise RuntimeError("colmap4d.ray_depth SDK is not installed on this compute node")
        if not callable(getattr(rd_mod, "read_image_ray_depth", None)) or not callable(
            getattr(rd_mod, "lift_pixels_local_xyz", None)
        ):
            raise RuntimeError(
                "colmap4d.ray_depth is missing read_image_ray_depth or lift_pixels_local_xyz"
            )
        effective_source: DenseSourceKind = "ray_grid_depth"
    elif source == "point_map":
        if pm_mod is None:
            raise RuntimeError("colmap4d.point_map SDK is not installed on this compute node")
        effective_source = "point_map"
    else:
        effective_source = "none"
        rd_diag: str | None = None
        if (
            rd_mod is not None
            and callable(getattr(rd_mod, "read_image_ray_depth", None))
            and callable(getattr(rd_mod, "lift_pixels_local_xyz", None))
        ):
            first_id = image_ids[0]
            try:
                res = rd_mod.read_image_ray_depth(sparse, first_id)
            except (FileNotFoundError, KeyError):
                res = None
            if (
                res is not None
                and isinstance(res, tuple)
                and len(res) >= 2
                and res[0] is not None
                and res[1] is not None
            ):
                effective_source = "ray_grid_depth"
                prefetched_rd[first_id] = (res[0], res[1])
        elif _dir_has_ray_depth_markers(sparse):
            rd_diag = (
                "Model contains ray_grid/depth_map data, but colmap4d.ray_depth SDK is not "
                "installed on this compute node"
            )

        if effective_source == "none":
            has_pm, _pm_count, pm_diag = _probe_point_map(sparse)
            if has_pm:
                effective_source = "point_map"
            else:
                diag = rd_diag or pm_diag
                if diag:
                    raise RuntimeError(diag)
                raise FileNotFoundError(
                    f"No ray_grid/depth_map or point_map dense source available in {sparse}"
                )

    per_image_budget = max(1, max_points // len(image_ids))
    xyz_chunks: list = []
    rgb_chunks: list = []
    time_chunks: list[int | None] = []
    total_pixels = 0
    total_sampled = 0
    used_strides: list[int] = []
    rgb_hits = 0
    rgb_misses = 0

    for iid in image_ids:
        im = selected[iid]
        pixel_domain = None
        if effective_source == "ray_grid_depth":
            assert rd_mod is not None
            if iid in prefetched_rd:
                rays, depth = prefetched_rd.pop(iid)
            else:
                try:
                    res = rd_mod.read_image_ray_depth(sparse, iid)
                except (FileNotFoundError, KeyError) as exc:
                    raise FileNotFoundError(
                        f"Missing ray_grid/depth_map for image_id={iid}: {exc}"
                    ) from exc
                if res is None or not isinstance(res, tuple) or len(res) < 2:
                    raise FileNotFoundError(f"No ray_grid/depth_map returned for image_id={iid}")
                rays, depth = res[0], res[1]
                if rays is None or depth is None:
                    raise FileNotFoundError(f"Empty ray_grid/depth_map for image_id={iid}")

            depth_meta = getattr(depth, "meta", None)
            if depth_meta is not None:
                dep_cam_id = getattr(depth_meta, "camera_id", None)
                if dep_cam_id is not None and int(dep_cam_id) != int(im.camera_id):
                    raise ValueError(
                        f"depth_map camera_id ({dep_cam_id}) != COLMAP image {iid} "
                        f"camera_id ({im.camera_id})"
                    )
                pixel_domain = getattr(depth_meta, "pixel_domain", None)

            height, width = _depth_hw(depth)
            total_pixels += height * width
            step = (
                int(stride)
                if stride is not None
                else max(1, math.ceil(math.sqrt((height * width) / per_image_budget)))
            )
            used_strides.append(step)
            xs, ys = _sample_grid_indices(height, width, step, np)
            total_sampled += len(xs)
            uv = np.stack([xs, ys], axis=-1).astype(np.float64)
            xyz_local_raw, valid_raw = rd_mod.lift_pixels_local_xyz(
                depth, rays, uv, coord_space="integer_center"
            )
            xyz_local = np.asarray(xyz_local_raw, dtype=np.float64).reshape(-1, 3)
            valid_mask = np.asarray(valid_raw, dtype=bool).reshape(-1)
            if xyz_local.shape[0] != len(xs) or valid_mask.shape[0] != len(xs):
                raise ValueError(
                    f"lift_pixels_local_xyz length mismatch for image_id={iid}: "
                    f"uv={len(xs)}, xyz={xyz_local.shape}, valid={valid_mask.shape}"
                )
        else:
            assert pm_mod is not None
            pm = pm_mod.load_point_map(sparse, iid, mmap_mode="r")
            if pm is None:
                raise FileNotFoundError(f"Point map not indexed for image_id={iid}")
            try:
                height, width = int(pm.shape[0]), int(pm.shape[1])
                total_pixels += height * width
                step = (
                    int(stride)
                    if stride is not None
                    else max(1, math.ceil(math.sqrt((height * width) / per_image_budget)))
                )
                used_strides.append(step)
                xs, ys = _sample_grid_indices(height, width, step, np)
                total_sampled += len(xs)
                xyz_local = np.asarray(pm[ys, xs], dtype=np.float64).reshape(-1, 3)
                valid_mask = np.ones(xyz_local.shape[0], dtype=bool)
            finally:
                _close_memmap(pm, np)

        keep = valid_mask & np.isfinite(xyz_local).all(axis=1)
        if not keep.any():
            continue
        xyz_valid = xyz_local[keep]
        xs_valid = xs[keep]
        ys_valid = ys[keep]

        # Enforce strict per-image cap when explicit stride still exceeds budget.
        if stride is not None and xyz_valid.shape[0] > per_image_budget:
            idx = np.linspace(0, xyz_valid.shape[0] - 1, per_image_budget, dtype=np.int64)
            xyz_valid = xyz_valid[idx]
            xs_valid = xs_valid[idx]
            ys_valid = ys_valid[idx]

        sdk_to_world = getattr(rd_mod, "local_xyz_to_world_xyz", None) if rd_mod else None
        if effective_source == "ray_grid_depth" and callable(sdk_to_world):
            xyz_world = np.asarray(sdk_to_world(xyz_valid, im.qvec, im.tvec), dtype=np.float64)
        else:
            xyz_world = _camera_local_to_world(xyz_valid, im.qvec, im.tvec, np)
        finite_world = np.isfinite(xyz_world).all(axis=1)
        if not finite_world.all():
            xyz_world = xyz_world[finite_world]
            xs_valid = xs_valid[finite_world]
            ys_valid = ys_valid[finite_world]
        if xyz_world.shape[0] == 0:
            continue

        rgb, matched_rgb = _sample_image_rgb(
            images_root,
            im.name,
            xs_valid,
            ys_valid,
            height,
            width,
            np,
            pixel_domain=pixel_domain,
        )
        if matched_rgb:
            rgb_hits += 1
        else:
            rgb_misses += 1

        xyz_chunks.append(xyz_world)
        rgb_chunks.append(rgb)
        time_chunks.append(times_by_id.get(iid))

    points_bytes, times_bytes, shown, timed_points = _pack_points_and_times(
        xyz_chunks, rgb_chunks, time_chunks, np
    )

    if rgb_hits > 0 and rgb_misses == 0:
        color_source = "images"
    elif rgb_hits > 0:
        color_source = "partial"
    else:
        color_source = "fallback"

    return {
        "source": effective_source,
        "image_ids": list(image_ids),
        "total_pixels": total_pixels,
        "sampled_pixels": total_sampled,
        "shown": shown,
        "timed_points": timed_points,
        "has_time": timed_points > 0,
        "stride": max(used_strides) if used_strides else (stride or 1),
        "color_source": color_source,
        "files": [
            {"name": "points3D.bin", "base64": base64.b64encode(points_bytes).decode("ascii")},
            {"name": "points_t.bin", "base64": base64.b64encode(times_bytes).decode("ascii")},
        ],
    }
