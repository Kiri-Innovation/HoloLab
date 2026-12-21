"""Tests for unified global random-subsampled COLMAP4D point_map previews."""

from __future__ import annotations

import base64
import json
import struct
import time
from pathlib import Path

import numpy as np
from colmap4d import point_map as pm_sdk
from colmap4d import ray_depth as rd_sdk
from colmap4d.colmap_io import (
    Camera,
    Image,
    Point3D,
    write_cameras_bin,
    write_images_bin,
    write_points3D_bin,
)
from colmap4d.sidecar import write_times_bin
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image as PILImage

from hololab.node.format_preview import mount_format_previews

_U64 = struct.Struct("<Q")
_POINT = struct.Struct("<QdddBBBdQ")
_POINT_TIME = struct.Struct("<Qq")


def _decode_points3d_bin(
    raw: bytes,
) -> dict[int, tuple[tuple[float, float, float], tuple[int, int, int]]]:
    (count,) = _U64.unpack_from(raw, 0)
    pos = 8
    out: dict[int, tuple[tuple[float, float, float], tuple[int, int, int]]] = {}
    for _ in range(count):
        pid, x, y, z, r, g, b, _err, tracks = _POINT.unpack_from(raw, pos)
        pos += _POINT.size + tracks * 8
        out[pid] = ((x, y, z), (r, g, b))
    assert pos == len(raw)
    return out


def _decode_points_t_bin(raw: bytes) -> dict[int, int]:
    (count,) = _U64.unpack_from(raw, 0)
    pos = 8
    out: dict[int, int] = {}
    for _ in range(count):
        pid, t_ns = _POINT_TIME.unpack_from(raw, pos)
        pos += _POINT_TIME.size
        out[pid] = t_ns
    assert pos == len(raw)
    return out


def _parse_ndjson_stream(body: bytes):
    chunks = [json.loads(line) for line in body.decode("utf-8").splitlines() if line.strip()]
    all_pts: dict[int, tuple[tuple[float, float, float], tuple[int, int, int]]] = {}
    all_times: dict[int, int] = {}
    per_chunk_times: list[set[int]] = []
    for c in chunks:
        files = {f["name"]: base64.b64decode(f["base64"]) for f in c["files"]}
        pts = _decode_points3d_bin(files["points3D.bin"])
        ts = _decode_points_t_bin(files["points_t.bin"])
        # IDs must be globally unique across chunks.
        assert not (set(pts) & set(all_pts))
        all_pts.update(pts)
        all_times.update(ts)
        per_chunk_times.append(set(ts.values()))
    return chunks, all_pts, all_times, per_chunk_times


def _make_client(workspace: Path, cache_dir: Path, monkeypatch) -> TestClient:
    monkeypatch.setattr("hololab.node.format_preview_cache.user_data_dir", lambda: cache_dir)
    app = FastAPI()

    def resolve(sub: str) -> Path | None:
        p = (workspace / sub).resolve()
        try:
            p.relative_to(workspace.resolve())
        except ValueError:
            return None
        return p

    mount_format_previews(app, resolve)
    return TestClient(app)


def _write_base_colmap(
    bundle: Path,
    *,
    cameras: dict[int, Camera],
    images: dict[int, Image],
    times: dict[int, int] | None = None,
    points3d: dict[int, Point3D] | None = None,
    image_rgb: dict[str, tuple[int, int, int]] | None = None,
) -> Path:
    sparse = bundle / "sparse" / "0"
    sparse.mkdir(parents=True, exist_ok=True)
    write_cameras_bin(sparse / "cameras.bin", cameras)
    write_images_bin(sparse / "images.bin", images)
    write_points3D_bin(sparse / "points3D.bin", points3d or {})
    if times is not None:
        write_times_bin(sparse / "times.bin", times)
    if image_rgb:
        img_dir = bundle / "images"
        img_dir.mkdir(parents=True, exist_ok=True)
        for name, rgb in image_rgb.items():
            # Match camera dimensions of first image referencing this name.
            im = next(v for v in images.values() if v.name == name)
            cam = cameras[im.camera_id]
            arr = np.zeros((cam.height, cam.width, 3), dtype=np.uint8)
            arr[:, :] = rgb
            PILImage.fromarray(arr).save(img_dir / name)
    return sparse


def test_unified_c4pm_xyz_and_xyzrgb_embedded_color(tmp_path: Path, monkeypatch):
    bundle = tmp_path / "bundle_xyzrgb"
    cam = Camera(id=1, model="PINHOLE", width=8, height=6, params=[10.0, 10.0, 4.0, 3.0])
    # Pure translation: tvec = [1, 2, 3], qvec = [1,0,0,0] -> P_world = P_cam - [1,2,3]
    images = {
        1: Image(id=1, qvec=[1.0, 0.0, 0.0, 0.0], tvec=[1.0, 2.0, 3.0], camera_id=1, name="f1.png"),
        2: Image(id=2, qvec=[1.0, 0.0, 0.0, 0.0], tvec=[0.0, 0.0, 0.0], camera_id=1, name="f2.png"),
    }
    sparse = _write_base_colmap(
        bundle,
        cameras={1: cam},
        images=images,
        times={1: 100_000_000, 2: 200_000_000},
        # Deliberately omit images/ directory to prove embedded RGB needs zero PNG I/O!
    )
    dom = rd_sdk.PixelDomain.identity(8, 6, pixel_convention="integer_center")
    xyz1 = np.full((6, 8, 3), [5.0, 6.0, 7.0], dtype=np.float32)
    rgb1 = np.full((6, 8, 3), [12, 34, 56], dtype=np.uint8)
    xyz2 = np.full((6, 8, 3), [2.0, 3.0, 4.0], dtype=np.float32)
    rgb2 = np.full((6, 8, 3), [0.5, 0.25, 1.0], dtype=np.float32)

    pm_sdk.write_unified_point_map(
        sparse, image_id=1, camera_id=1, pixel_domain=dom, xyz=xyz1, rgb=rgb1, color_dtype="uint8"
    )
    pm_sdk.write_unified_point_map(
        sparse, image_id=2, camera_id=1, pixel_domain=dom, xyz=xyz2, rgb=rgb2, color_dtype="float32"
    )

    client = _make_client(tmp_path, tmp_path / "cache", monkeypatch)
    r_meta = client.get("/_format/colmap4d/bundle_xyzrgb?part=metadata")
    assert r_meta.status_code == 200
    meta = r_meta.json()["result"]
    assert meta["point_source"] == "point_map"
    assert meta["dense_image_count"] == 2
    assert meta["dense_total_pixels"] == 96
    assert meta["dense_source_format"] == "unified_v2"
    assert meta["dense_fields"] == ["X", "Y", "Z", "R", "G", "B"]

    r_pts = client.get("/_format/colmap4d/bundle_xyzrgb?part=points&stream=true&budget=96&chunk=50")
    assert r_pts.status_code == 200
    assert r_pts.headers["x-hololab-preview-cache"] == "miss"
    chunks, pts, times, _ = _parse_ndjson_stream(r_pts.content)
    assert chunks[-1]["done"] is True
    assert chunks[-1]["total"] == 96
    assert chunks[-1]["shown"] == 96
    assert chunks[-1]["color_source"] == "point_map"
    assert len(pts) == 96
    assert len(times) == 96

    # Check exact world coordinates + embedded RGB + real per-frame timestamps.
    f1_pts = [(xyz, rgb) for pid, (xyz, rgb) in pts.items() if times[pid] == 100_000_000]
    f2_pts = [(xyz, rgb) for pid, (xyz, rgb) in pts.items() if times[pid] == 200_000_000]
    assert len(f1_pts) == 48 and len(f2_pts) == 48
    for xyz, rgb in f1_pts:
        assert np.allclose(xyz, [4.0, 4.0, 4.0], atol=1e-5)
        assert rgb == (12, 34, 56)
    for xyz, rgb in f2_pts:
        assert np.allclose(xyz, [2.0, 3.0, 4.0], atol=1e-5)
        assert rgb == (128, 64, 255)

    # Second call hits cache identically.
    r_hit = client.get("/_format/colmap4d/bundle_xyzrgb?part=points&stream=true&budget=96&chunk=50")
    assert r_hit.status_code == 200
    assert r_hit.headers["x-hololab-preview-cache"] == "hit"
    assert r_hit.content == r_pts.content


def test_unified_c4pm_depth_pinhole_and_decoupled_ray_grid(tmp_path: Path, monkeypatch):
    bundle = tmp_path / "bundle_depth_modes"
    # Image 1: D + PINHOLE camera intrinsics (ray_grid_id=None) + external PNG RGB
    # Image 2: RGBD + decoupled camera-shared ray_grid + embedded RGB
    cam1 = Camera(id=1, model="PINHOLE", width=6, height=4, params=[10.0, 10.0, 3.0, 2.0])
    cam2 = Camera(id=2, model="PINHOLE", width=6, height=4, params=[20.0, 20.0, 3.0, 2.0])
    images = {
        1: Image(id=1, qvec=[1.0, 0.0, 0.0, 0.0], tvec=[0.0, 0.0, 0.0], camera_id=1, name="p1.png"),
        2: Image(id=2, qvec=[1.0, 0.0, 0.0, 0.0], tvec=[0.0, 0.0, 1.0], camera_id=2, name="p2.png"),
    }
    sparse = _write_base_colmap(
        bundle,
        cameras={1: cam1, 2: cam2},
        images=images,
        times={1: 0, 2: 500_000_000},
        image_rgb={"p1.png": (200, 100, 50)},
    )
    dom = rd_sdk.PixelDomain.identity(6, 4, pixel_convention="integer_center")
    d1 = np.full((4, 6), 2.0, dtype=np.float32)
    pm_sdk.write_unified_point_map(
        sparse, image_id=1, camera_id=1, pixel_domain=dom, depth=d1, depth_kind="z_depth"
    )

    # Decoupled ray_grid for cam2 (z_normalized rays from cam2 intrinsics).
    rg = pm_sdk.camera_to_ray_grid(cam2, dom, ray_grid_id="cam_2_grid", dtype="float32")
    rd_sdk.write_ray_grid(
        sparse,
        ray_grid_id=rg.meta.ray_grid_id,
        binding=rg.meta.binding,
        pixel_domain=rg.meta.pixel_domain,
        rays=rg.rays,
        ray_encoding=rg.meta.ray_encoding,
        dtype=rg.meta.dtype,
    )
    d2 = np.full((4, 6), 4.0, dtype=np.float32)
    rgb2 = np.full((4, 6, 3), [10, 200, 30], dtype=np.uint8)
    pm_sdk.write_unified_point_map(
        sparse,
        image_id=2,
        camera_id=2,
        ray_grid_id="cam_2_grid",
        pixel_domain=dom,
        depth=d2,
        rgb=rgb2,
        color_dtype="uint8",
        depth_kind="z_depth",
    )

    client = _make_client(tmp_path, tmp_path / "cache", monkeypatch)
    r_pts = client.get(
        "/_format/colmap4d/bundle_depth_modes?part=points&stream=true&budget=48&chunk=48"
    )
    assert r_pts.status_code == 200
    chunks, pts, times, _ = _parse_ndjson_stream(r_pts.content)
    assert chunks[-1]["shown"] == 48
    assert chunks[-1]["color_source"] == "mixed"

    f1_pts = [(xyz, rgb) for pid, (xyz, rgb) in pts.items() if times[pid] == 0]
    f2_pts = [(xyz, rgb) for pid, (xyz, rgb) in pts.items() if times[pid] == 500_000_000]
    assert len(f1_pts) == 24 and len(f2_pts) == 24
    # PINHOLE z_depth=2.0 with identity pose -> Z_world == 2.0, X_world = (col+0.5 - 3)/10 * 2
    for xyz, rgb in f1_pts:
        assert abs(xyz[2] - 2.0) < 1e-5
        assert rgb == (200, 100, 50)
    # RayGrid z_depth=4.0 with tvec=[0,0,1] -> Z_world == 3.0, embedded RGB (10,200,30)
    for xyz, rgb in f2_pts:
        assert abs(xyz[2] - 3.0) < 1e-5
        assert rgb == (10, 200, 30)


def test_point_map_own_time_center_sdk_and_cross_clock_domain_safety(tmp_path: Path, monkeypatch):
    from colmap4d.sidecar import write_time_meta

    # 1. Single shared clock domain: explicit > inherit_image > none (untimed), never fabricating.
    bundle = tmp_path / "bundle_own_time"
    cam = Camera(id=1, model="PINHOLE", width=4, height=4, params=[10.0, 10.0, 2.0, 2.0])
    images = {
        1: Image(id=1, qvec=[1.0, 0.0, 0.0, 0.0], tvec=[0.0, 0.0, 0.0], camera_id=1, name="a.png"),
        2: Image(id=2, qvec=[1.0, 0.0, 0.0, 0.0], tvec=[0.0, 0.0, 0.0], camera_id=1, name="b.png"),
        3: Image(id=3, qvec=[1.0, 0.0, 0.0, 0.0], tvec=[0.0, 0.0, 0.0], camera_id=1, name="c.png"),
    }
    # times.bin has 100ns, 200ns, 300ns under clock_domain="rig_clock".
    sparse = _write_base_colmap(
        bundle,
        cameras={1: cam},
        images=images,
        times={1: 100, 2: 200, 3: 300},
    )
    write_time_meta(sparse / "time_meta.json", {"clock_domain": "rig_clock", "synchronized": True})
    dom = rd_sdk.PixelDomain.identity(4, 4, pixel_convention="integer_center")
    xyz = np.full((4, 4, 3), [0.0, 0.0, 1.0], dtype=np.float32)

    # Frame 1: explicit own time_ns=999 in matching clock_domain="rig_clock" (differs from times.bin=100!).
    pm_sdk.write_unified_point_map(
        sparse,
        image_id=1,
        camera_id=1,
        pixel_domain=dom,
        xyz=xyz,
        time_source="explicit",
        time_ns=999,
        clock_domain="rig_clock",
    )
    # Frame 2: explicit time_source="none" (must NOT inherit times.bin=200 or fabricate 0!).
    pm_sdk.write_unified_point_map(
        sparse, image_id=2, camera_id=1, pixel_domain=dom, xyz=xyz, time_source="none"
    )
    # Frame 3: default time_source="inherit_image" -> inherits times.bin=300
    pm_sdk.write_unified_point_map(sparse, image_id=3, camera_id=1, pixel_domain=dom, xyz=xyz)

    client = _make_client(tmp_path, tmp_path / "cache", monkeypatch)
    r_meta = client.get("/_format/colmap4d/bundle_own_time?part=metadata")
    assert r_meta.status_code == 200
    assert r_meta.json()["result"]["dense_time_sync_status"] == "synchronized"
    assert r_meta.json()["result"]["dense_clock_domains"] == ["rig_clock"]

    r_pts = client.get(
        "/_format/colmap4d/bundle_own_time?part=points&stream=true&budget=48&chunk=48"
    )
    assert r_pts.status_code == 200
    chunks, pts, times, _ = _parse_ndjson_stream(r_pts.content)
    assert chunks[-1]["time_sync_status"] == "synchronized"
    assert len(pts) == 48
    # 16 pts with explicit t=999, 16 pts with inherited t=300, 16 pts untimed (absent from times!)
    vals = list(times.values())
    assert vals.count(999) == 16
    assert vals.count(300) == 16
    assert vals.count(100) == 0
    assert vals.count(200) == 0
    assert len(times) == 32

    # 2. Mixed clock domains across point_maps -> MUST NOT merge or fabricate sync!
    bundle_mix = tmp_path / "bundle_mixed_domains"
    sparse_mix = _write_base_colmap(
        bundle_mix, cameras={1: cam}, images={1: images[1], 2: images[2]}, times=None
    )
    pm_sdk.write_unified_point_map(
        sparse_mix,
        image_id=1,
        camera_id=1,
        pixel_domain=dom,
        xyz=xyz,
        time_source="explicit",
        time_ns=1_000,
        clock_domain="cam_clock_a",
    )
    pm_sdk.write_unified_point_map(
        sparse_mix,
        image_id=2,
        camera_id=1,
        pixel_domain=dom,
        xyz=xyz,
        time_source="explicit",
        time_ns=2_000,
        clock_domain="cam_clock_b",
    )
    r_mix = client.get(
        "/_format/colmap4d/bundle_mixed_domains?part=points&stream=true&budget=32&chunk=32"
    )
    assert r_mix.status_code == 200
    chunks_m, pts_m, times_m, _ = _parse_ndjson_stream(r_mix.content)
    assert chunks_m[-1]["time_sync_status"] == "mixed_clock_domains"
    assert chunks_m[-1]["clock_domains"] == ["cam_clock_a", "cam_clock_b"]
    assert len(pts_m) == 32
    assert len(times_m) == 0  # Refused cross-domain merge!

    # 3. Point_map clock_domain conflicts with image time_meta.json -> MUST NOT pseudo-sync!
    bundle_conflict = tmp_path / "bundle_domain_conflict"
    sparse_c = _write_base_colmap(
        bundle_conflict, cameras={1: cam}, images={1: images[1]}, times={1: 100}
    )
    write_time_meta(
        sparse_c / "time_meta.json", {"clock_domain": "camera_clock", "synchronized": True}
    )
    pm_sdk.write_unified_point_map(
        sparse_c,
        image_id=1,
        camera_id=1,
        pixel_domain=dom,
        xyz=xyz,
        time_source="explicit",
        time_ns=999_000,
        clock_domain="lidar_clock",
    )
    r_conf = client.get(
        "/_format/colmap4d/bundle_domain_conflict?part=points&stream=true&budget=16&chunk=16"
    )
    assert r_conf.status_code == 200
    chunks_c, pts_c, times_c, _ = _parse_ndjson_stream(r_conf.content)
    assert chunks_c[-1]["time_sync_status"] == "clock_domain_mismatch_with_images"
    assert len(pts_c) == 16
    assert len(times_c) == 0  # Refused cross-domain merge with images!


def test_global_fair_sampling_unequal_resolutions_invalid_masks_and_chunk0_time_span(
    tmp_path: Path, monkeypatch
):
    bundle = tmp_path / "bundle_fair"
    # Frame 1: 40x40 = 1600 px, 100% valid -> 1600 valid
    # Frame 2: 20x20 = 400 px, 100% valid -> 400 valid (4:1 ratio with Frame 1)
    # Frame 3: 40x40 = 1600 px, 25% valid -> 400 valid (1:4 ratio with Frame 1, 1:1 with Frame 2)
    # Total raw = 3600, total valid = 2400. Sample budget = 1200 -> exact expected valid counts:
    # Frame 1: ~800 (2/3), Frame 2: ~200 (1/6), Frame 3: ~200 (1/6) (triggers Round 2 refill!).
    cam_big = Camera(id=1, model="PINHOLE", width=40, height=40, params=[20.0, 20.0, 20.0, 20.0])
    cam_small = Camera(id=2, model="PINHOLE", width=20, height=20, params=[10.0, 10.0, 10.0, 10.0])
    images = {
        1: Image(id=1, qvec=[1.0, 0.0, 0.0, 0.0], tvec=[0.0, 0.0, 0.0], camera_id=1, name="f1.png"),
        2: Image(id=2, qvec=[1.0, 0.0, 0.0, 0.0], tvec=[0.0, 0.0, 0.0], camera_id=2, name="f2.png"),
        3: Image(id=3, qvec=[1.0, 0.0, 0.0, 0.0], tvec=[0.0, 0.0, 0.0], camera_id=1, name="f3.png"),
    }
    sparse = _write_base_colmap(
        bundle,
        cameras={1: cam_big, 2: cam_small},
        images=images,
        times={1: 1_000_000_000, 2: 2_000_000_000, 3: 3_000_000_000},
    )
    dom_big = rd_sdk.PixelDomain.identity(40, 40, pixel_convention="integer_center")
    dom_small = rd_sdk.PixelDomain.identity(20, 20, pixel_convention="integer_center")

    xyz_big = np.full((40, 40, 3), [1.0, 0.0, 2.0], dtype=np.float32)
    xyz_small = np.full((20, 20, 3), [2.0, 0.0, 2.0], dtype=np.float32)
    mask_quarter = np.zeros((40, 40), dtype=bool)
    mask_quarter[:10, :] = True  # exact 25% valid (400/1600)
    xyz_masked = np.full((40, 40, 3), [3.0, 0.0, 2.0], dtype=np.float32)
    xyz_masked[~mask_quarter] = np.nan

    pm_sdk.write_unified_point_map(
        sparse, image_id=1, camera_id=1, pixel_domain=dom_big, xyz=xyz_big
    )
    pm_sdk.write_unified_point_map(
        sparse, image_id=2, camera_id=2, pixel_domain=dom_small, xyz=xyz_small
    )
    pm_sdk.write_unified_point_map(
        sparse,
        image_id=3,
        camera_id=1,
        pixel_domain=dom_big,
        xyz=xyz_masked,
        valid_mask=mask_quarter,
    )

    client = _make_client(tmp_path, tmp_path / "cache", monkeypatch)
    r_pts = client.get(
        "/_format/colmap4d/bundle_fair?part=points&stream=true&budget=1200&chunk=400"
    )
    assert r_pts.status_code == 200
    chunks, pts, times, _ = _parse_ndjson_stream(r_pts.content)
    assert chunks[-1]["done"] is True
    assert chunks[-1]["total"] == 3600
    assert chunks[-1]["shown"] == 1200
    assert len(pts) == 1200

    c1 = sum(1 for t in times.values() if t == 1_000_000_000)
    c2 = sum(1 for t in times.values() if t == 2_000_000_000)
    c3 = sum(1 for t in times.values() if t == 3_000_000_000)
    assert c1 + c2 + c3 == 1200
    # True proportions: c1 ≈ 800, c2 ≈ 200, c3 ≈ 200 (never fixed 400/400/400!).
    assert 740 <= c1 <= 860, f"expected ~800 for frame 1, got {c1}"
    assert 155 <= c2 <= 245, f"expected ~200 for frame 2, got {c2}"
    assert 155 <= c3 <= 245, f"expected ~200 for frame 3, got {c3}"

    # Verify chunk-0 time-span coverage on a 20-frame timeline.
    bundle_t = tmp_path / "bundle_span"
    cam = Camera(id=1, model="PINHOLE", width=10, height=10, params=[10.0, 10.0, 5.0, 5.0])
    imgs_t = {
        i: Image(
            id=i, qvec=[1.0, 0.0, 0.0, 0.0], tvec=[0.0, 0.0, 0.0], camera_id=1, name=f"f{i}.png"
        )
        for i in range(1, 21)
    }
    times_t = {i: (i - 1) * 1_000_000_000 for i in range(1, 21)}
    sparse_t = _write_base_colmap(bundle_t, cameras={1: cam}, images=imgs_t, times=times_t)
    dom_t = rd_sdk.PixelDomain.identity(10, 10, pixel_convention="integer_center")
    xyz_t = np.full((10, 10, 3), [0.0, 0.0, 1.0], dtype=np.float32)
    for i in range(1, 21):
        pm_sdk.write_unified_point_map(
            sparse_t, image_id=i, camera_id=1, pixel_domain=dom_t, xyz=xyz_t
        )

    r_span = client.get(
        "/_format/colmap4d/bundle_span?part=points&stream=true&budget=1000&chunk=250"
    )
    assert r_span.status_code == 200
    chunks_t, _pts_t, _ts_t, per_chunk_times = _parse_ndjson_stream(r_span.content)
    assert len(chunks_t) >= 2
    # Chunk 0 MUST already cover both earliest (t=0s) and latest (t=19s) timestamps!
    assert 0 in per_chunk_times[0]
    assert 19_000_000_000 in per_chunk_times[0]
    assert 10_000_000_000 in per_chunk_times[0] or 9_000_000_000 in per_chunk_times[0]


def test_legacy_v0_timeless_and_standard_points3d_precedence_and_cache_invalidation(
    tmp_path: Path, monkeypatch
):
    # 1. Legacy v0 point_map without times.bin -> must NOT fabricate timestamps.
    bundle_leg = tmp_path / "bundle_legacy_timeless"
    cam = Camera(id=1, model="PINHOLE", width=6, height=4, params=[10.0, 10.0, 3.0, 2.0])
    images = {
        1: Image(
            id=1, qvec=[1.0, 0.0, 0.0, 0.0], tvec=[0.0, 0.0, 0.0], camera_id=1, name="img1.png"
        ),
    }
    sparse_leg = _write_base_colmap(
        bundle_leg,
        cameras={1: cam},
        images=images,
        times=None,
        image_rgb={"img1.png": (11, 22, 33)},
    )
    pm_sdk.write_point_map(sparse_leg, 1, np.full((4, 6, 3), [1.0, 2.0, 3.0], dtype="<f4"))

    client = _make_client(tmp_path, tmp_path / "cache", monkeypatch)
    r_leg = client.get(
        "/_format/colmap4d/bundle_legacy_timeless?part=points&stream=true&budget=24&chunk=24"
    )
    assert r_leg.status_code == 200
    chunks, pts, times, _ = _parse_ndjson_stream(r_leg.content)
    assert chunks[-1]["shown"] == 24
    assert len(pts) == 24
    assert len(times) == 0  # zero fabricated timestamps!
    assert all(rgb == (11, 22, 33) for _xyz, rgb in pts.values())

    # Cache invalidates when legacy .npy is overwritten.
    time.sleep(0.02)
    pm_sdk.write_point_map(sparse_leg, 1, np.full((4, 6, 3), [9.0, 8.0, 7.0], dtype="<f4"))
    r_leg2 = client.get(
        "/_format/colmap4d/bundle_legacy_timeless?part=points&stream=true&budget=24&chunk=24"
    )
    assert r_leg2.status_code == 200
    assert r_leg2.headers["x-hololab-preview-cache"] == "miss"
    _, pts2, _, _ = _parse_ndjson_stream(r_leg2.content)
    assert all(np.allclose(xyz, [9.0, 8.0, 7.0], atol=1e-5) for xyz, _rgb in pts2.values())

    # 2. Non-empty standard points3D takes precedence over point_map.
    bundle_std = tmp_path / "bundle_std"
    sparse_std = _write_base_colmap(
        bundle_std,
        cameras={1: cam},
        images=images,
        points3d={
            10: Point3D(id=10, xyz=[7.0, 8.0, 9.0], rgb=[255, 0, 0], error=0.0, track=[]),
        },
    )
    pm_sdk.write_point_map(sparse_std, 1, np.full((4, 6, 3), [1.0, 1.0, 1.0], dtype="<f4"))
    r_meta = client.get("/_format/colmap4d/bundle_std?part=metadata")
    assert r_meta.status_code == 200
    assert r_meta.json()["result"]["point_source"] == "points3d"
    r_std = client.get("/_format/colmap4d/bundle_std?part=points&stream=true&budget=10&chunk=10")
    assert r_std.status_code == 200
    _, std_pts, _, _ = _parse_ndjson_stream(r_std.content)
    assert list(std_pts.keys()) == [10]
    assert np.allclose(std_pts[10][0], [7.0, 8.0, 9.0])

    # 3. Non-stream part=points JSON fallback also works for point_map.
    r_json = client.get("/_format/colmap4d/bundle_legacy_timeless?part=points&budget=12")
    assert r_json.status_code == 200
    res_j = r_json.json()["result"]
    assert res_j["point_source"] == "point_map"
    assert res_j["shown"] == 12
    assert res_j["total"] == 24


def test_diagnostics_for_missing_ray_grid_and_unsupported_camera(tmp_path: Path, monkeypatch):
    bundle = tmp_path / "bundle_bad_cam"
    # FOV camera is NOT in SUPPORTED_CAMERA_UNPROJECTION_MODELS for depth-only without ray_grid.
    cam_fov = Camera(id=1, model="FOV", width=4, height=4, params=[10.0, 10.0, 2.0, 2.0, 0.5])
    images = {
        1: Image(id=1, qvec=[1.0, 0.0, 0.0, 0.0], tvec=[0.0, 0.0, 0.0], camera_id=1, name="a.png"),
    }
    sparse = _write_base_colmap(bundle, cameras={1: cam_fov}, images=images)
    dom = rd_sdk.PixelDomain.identity(4, 4, pixel_convention="integer_center")
    pm_sdk.write_unified_point_map(
        sparse,
        image_id=1,
        camera_id=1,
        pixel_domain=dom,
        depth=np.full((4, 4), 2.0, dtype=np.float32),
        depth_kind="z_depth",
    )

    client = _make_client(tmp_path, tmp_path / "cache", monkeypatch)
    r_meta = client.get("/_format/colmap4d/bundle_bad_cam?part=metadata")
    assert r_meta.status_code == 200
    meta = r_meta.json()["result"]
    assert meta["point_source"] == "none"
    assert "FOV" in (meta["dense_diagnostic"] or "")

    r_pts = client.get("/_format/colmap4d/bundle_bad_cam?part=points&stream=true&budget=16")
    assert r_pts.status_code == 422
    assert "FOV" in r_pts.json()["detail"]
