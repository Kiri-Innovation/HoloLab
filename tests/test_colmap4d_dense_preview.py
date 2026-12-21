"""Tests for bounded per-frame dense COLMAP4D preview (ray_grid+depth_map & point_map)."""

from __future__ import annotations

import base64
import json
import math
import os
import struct
import sys
import types
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image as PILImage

from hololab.node.fileserver import create_fileserver_app
from hololab.node.format_preview_cache import library_identity


def _decode_points3d_bin(raw: bytes) -> list[tuple]:
    count = struct.unpack_from("<Q", raw, 0)[0]
    assert len(raw) == 8 + count * 51
    return [struct.unpack_from("<QdddBBBdQ", raw, 8 + i * 51) for i in range(count)]


def _decode_points_t_bin(raw: bytes) -> dict[int, int]:
    count = struct.unpack_from("<Q", raw, 0)[0]
    assert len(raw) == 8 + count * 16
    return dict(struct.unpack_from("<Qq", raw, 8 + i * 16) for i in range(count))


def _write_minimal_colmap_model(
    root: Path,
    *,
    poses: list[tuple[int, list[float], list[float], str]],
    times: dict[int, int] | None = None,
    points3d_count: int = 0,
    width: int = 8,
    height: int = 6,
    rgb_images: dict[str, np.ndarray] | None = None,
) -> Path:
    sparse = root / "sparse" / "0"
    sparse.mkdir(parents=True, exist_ok=True)
    cam_lines = [
        f"{iid} PINHOLE {width} {height} 10.0 10.0 {width / 2.0} {height / 2.0}\n"
        for iid, *_ in poses
    ]
    (sparse / "cameras.txt").write_text("".join(cam_lines), encoding="utf-8")

    img_lines = []
    for iid, qvec, tvec, name in poses:
        qw, qx, qy, qz = qvec
        tx, ty, tz = tvec
        img_lines.append(f"{iid} {qw} {qx} {qy} {qz} {tx} {ty} {tz} {iid} {name}\n\n")
    (sparse / "images.txt").write_text("".join(img_lines), encoding="utf-8")

    if points3d_count == 0:
        (sparse / "points3D.bin").write_bytes(struct.pack("<Q", 0))
    else:
        buf = bytearray(struct.pack("<Q", points3d_count))
        for i in range(1, points3d_count + 1):
            buf += struct.pack("<QdddBBBdQ", i, float(i), 0.0, 1.0, 10, 20, 30, 0.1, 0)
        (sparse / "points3D.bin").write_bytes(bytes(buf))

    if times is not None:
        tbuf = bytearray(struct.pack("<Q", len(times)))
        for iid, t_ns in sorted(times.items()):
            tbuf += struct.pack("<Iq", iid, t_ns)
        (sparse / "times.bin").write_bytes(bytes(tbuf))
        (sparse / "time_meta.json").write_text(
            json.dumps({"colmap4d_spec": "1.0", "time_unit": "ns"}),
            encoding="utf-8",
        )

    if rgb_images:
        images_dir = root / "images"
        images_dir.mkdir(parents=True, exist_ok=True)
        for name, arr in rgb_images.items():
            PILImage.fromarray(arr.astype(np.uint8), mode="RGB").save(
                images_dir / name, format="PNG"
            )

    return sparse


def _make_fake_ray_depth_module(
    *,
    per_image_depth: dict[int, np.ndarray],
    per_image_rays: dict[int, np.ndarray],
    call_log: list[tuple[str, int]],
):
    """Build a synthetic module matching the colmap4d.ray_depth contract."""
    mod = types.ModuleType("colmap4d.ray_depth")
    mod.__file__ = __file__

    def read_image_ray_depth(model_dir, image_id):
        iid = int(image_id)
        call_log.append(("read_image_ray_depth", iid))
        if iid not in per_image_depth:
            raise FileNotFoundError(f"missing depth for {iid}")
        return per_image_rays[iid], per_image_depth[iid]

    def lift_pixels_local_xyz(depth, rays, uv, coord_space="integer_center"):
        assert coord_space == "integer_center"
        uv_arr = np.asarray(uv, dtype=np.float64)
        xs = np.round(uv_arr[:, 0]).astype(np.int64)
        ys = np.round(uv_arr[:, 1]).astype(np.int64)
        d = depth[ys, xs]
        r = rays[ys, xs]
        valid = np.isfinite(d) & (d > 0) & np.isfinite(r).all(axis=-1)
        xyz = r * d[:, None]
        xyz = np.where(valid[:, None], xyz, np.nan)
        return xyz, valid

    mod.read_image_ray_depth = read_image_ray_depth
    mod.lift_pixels_local_xyz = lift_pixels_local_xyz
    return mod


def test_ray_depth_per_frame_world_pose_rgb_and_first_mid_last(tmp_path, monkeypatch):
    pytest.importorskip("colmap4d.preview")
    monkeypatch.setenv("HOLOLAB_HOME", str(tmp_path / "node-state"))
    library_identity.cache_clear()

    # 3 frames (first=1, middle=2, last=3) with non-trivial poses:
    # Frame 1: identity R_cw = I, t_cw = [0, 0, 0] -> P_world = P_cam
    # Frame 2: 90 deg rotation around Z: q = [cos(pi/4), 0, 0, sin(pi/4)], t_cw = [1, 2, 3]
    # Frame 3: identity R_cw = I, t_cw = [-2, 0.5, -1] -> P_world = P_cam + [2, -0.5, 1]
    s = math.sqrt(0.5)
    poses = [
        (1, [1.0, 0.0, 0.0, 0.0], [0.0, 0.0, 0.0], "f1.png"),
        (2, [s, 0.0, 0.0, s], [1.0, 2.0, 3.0], "f2.png"),
        (3, [1.0, 0.0, 0.0, 0.0], [-2.0, 0.5, -1.0], "f3.png"),
    ]
    times = {1: 0, 2: 80_000_000, 3: 160_000_000}

    h, w = 4, 6
    rgb_imgs = {}
    depths = {}
    rays = {}
    for iid, _q, _t, name in poses:
        img = np.zeros((h, w, 3), dtype=np.uint8)
        for y in range(h):
            for x in range(w):
                img[y, x] = [iid * 50, y * 40, x * 30]
        rgb_imgs[name] = img

        d = np.full((h, w), float(iid) + 1.0, dtype=np.float32)
        d[0, 0] = np.nan  # 1 invalid pixel per frame
        depths[iid] = d

        r = np.zeros((h, w, 3), dtype=np.float32)
        for y in range(h):
            for x in range(w):
                r[y, x] = [float(x) * 0.1, float(y) * 0.1, 1.0]
        rays[iid] = r

    root = tmp_path / "w" / "wf" / "rd_model"
    sparse = _write_minimal_colmap_model(
        root, poses=poses, times=times, points3d_count=0, width=w, height=h, rgb_images=rgb_imgs
    )
    (sparse / "depth_maps").mkdir()
    (sparse / "depth_maps" / "1.npy").write_bytes(b"d1")
    (sparse / "depth_maps" / "2.npy").write_bytes(b"d2")
    (sparse / "depth_maps" / "3.npy").write_bytes(b"d3")

    calls: list[tuple[str, int]] = []
    fake_rd = _make_fake_ray_depth_module(
        per_image_depth=depths, per_image_rays=rays, call_log=calls
    )

    with patch.dict(sys.modules, {"colmap4d.ray_depth": fake_rd}):
        library_identity.cache_clear()
        with TestClient(create_fileserver_app(workspace_root=tmp_path)) as http:
            meta = http.get("/_format/colmap4d/w/wf/rd_model?part=metadata").json()["result"]
            assert meta["point_source"] == "ray_grid_depth"
            assert meta["points3d_count"] == 0
            assert "ray_grid_depth" in meta["dense_sources"]
            # Metadata only probed 1 sample frame, NOT all 3 frames.
            assert len(calls) == 1

            calls.clear()
            # Request first, middle, and last frames individually.
            for iid, expected_t in [(1, 0), (2, 80_000_000), (3, 160_000_000)]:
                r = http.get(
                    f"/_format/colmap4d/w/wf/rd_model?part=frame&image_ids={iid}&max_points=100"
                )
                assert r.status_code == 200
                res = r.json()["result"]
                assert res["source"] == "ray_grid_depth"
                assert res["image_ids"] == [iid]
                assert res["total_pixels"] == h * w
                assert res["shown"] == h * w - 1  # (0,0) NaN dropped
                assert res["timed_points"] == h * w - 1
                assert res["has_time"] is True
                assert res["color_source"] == "images"

                by_name = {f["name"]: base64.b64decode(f["base64"]) for f in res["files"]}
                pts = _decode_points3d_bin(by_name["points3D.bin"])
                pt_times = _decode_points_t_bin(by_name["points_t.bin"])
                assert len(pts) == h * w - 1
                assert set(pt_times.values()) == {expected_t}

                # Verify exact world coordinates & RGB for pixel (x=1, y=0) -> first valid point (idx=0).
                _pid, wx, wy, wz, cr, cg, cb, _err, _trk = pts[0]
                assert (cr, cg, cb) == (iid * 50, 0, 30)
                p_cam = np.array([0.1 * (iid + 1.0), 0.0, 1.0 * (iid + 1.0)], dtype=np.float64)
                if iid == 1:
                    expected_w = p_cam
                elif iid == 2:
                    # R_cw rotates +X -> +Y, +Y -> -X (CCW 90 deg around Z), so R_cw^T rotates +X -> -Y, +Y -> +X
                    r_cw = np.array([[0.0, -1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]])
                    expected_w = r_cw.T @ (p_cam - np.array([1.0, 2.0, 3.0]))
                else:
                    expected_w = p_cam - np.array([-2.0, 0.5, -1.0])
                assert np.allclose([wx, wy, wz], expected_w, atol=1e-5)

            # Exactly 3 per-frame reads (one per requested frame, never full sequence expansion).
            assert calls == [
                ("read_image_ray_depth", 1),
                ("read_image_ray_depth", 2),
                ("read_image_ray_depth", 3),
            ]

            # Warm cache hit for frame 2 must NOT re-invoke SDK.
            calls.clear()
            r_hit = http.get(
                "/_format/colmap4d/w/wf/rd_model?part=frame&image_ids=2&max_points=100"
            )
            assert r_hit.status_code == 200
            assert calls == []

            # Editing frame 2's RGB invalidates frame 2, NOT frame 1!
            new_img = rgb_imgs["f2.png"].copy()
            new_img[0, 1] = [11, 22, 33]
            PILImage.fromarray(new_img, mode="RGB").save(root / "images" / "f2.png", format="PNG")
            os.utime(root / "images" / "f2.png", None)

            r_f1_still_hit = http.get(
                "/_format/colmap4d/w/wf/rd_model?part=frame&image_ids=1&max_points=100"
            )
            assert r_f1_still_hit.status_code == 200
            assert calls == []  # Frame 1 stayed cached (O(1) per-frame invalidation)!

            r_f2_recomputed = http.get(
                "/_format/colmap4d/w/wf/rd_model?part=frame&image_ids=2&max_points=100"
            )
            assert r_f2_recomputed.status_code == 200
            assert calls == [("read_image_ray_depth", 2)]
            by_name2 = {
                f["name"]: base64.b64decode(f["base64"])
                for f in r_f2_recomputed.json()["result"]["files"]
            }
            pts2 = _decode_points3d_bin(by_name2["points3D.bin"])
            assert pts2[0][4:7] == (11, 22, 33)


def test_timeless_dense_model_never_fabricates_timestamps_and_handles_missing_rgb(
    tmp_path, monkeypatch
):
    pytest.importorskip("colmap4d.preview")
    monkeypatch.setenv("HOLOLAB_HOME", str(tmp_path / "node-state"))
    library_identity.cache_clear()

    poses = [(1, [1.0, 0.0, 0.0, 0.0], [0.0, 0.0, 0.0], "missing.png")]
    root = tmp_path / "w" / "wf" / "timeless_rd"
    _write_minimal_colmap_model(
        root, poses=poses, times=None, points3d_count=0, width=4, height=4, rgb_images=None
    )

    depths = {1: np.full((4, 4), 2.0, dtype=np.float32)}
    rays = {1: np.broadcast_to(np.array([0.0, 0.0, 1.0], dtype=np.float32), (4, 4, 3)).copy()}
    fake_rd = _make_fake_ray_depth_module(per_image_depth=depths, per_image_rays=rays, call_log=[])

    with patch.dict(sys.modules, {"colmap4d.ray_depth": fake_rd}):
        library_identity.cache_clear()
        with TestClient(create_fileserver_app(workspace_root=tmp_path)) as http:
            r = http.get("/_format/colmap4d/w/wf/timeless_rd?part=frame&image_ids=1&max_points=100")
            assert r.status_code == 200
            res = r.json()["result"]
            assert res["has_time"] is False
            assert res["timed_points"] == 0
            assert res["color_source"] == "fallback"
            assert res["shown"] == 16
            by_name = {f["name"]: base64.b64decode(f["base64"]) for f in res["files"]}
            assert _decode_points_t_bin(by_name["points_t.bin"]) == {}
            pts = _decode_points3d_bin(by_name["points3D.bin"])
            assert pts[0][4:7] == (200, 200, 200)


def test_legacy_point_map_fallback_and_standard_points3d_precedence(tmp_path, monkeypatch):
    pytest.importorskip("colmap4d.preview")
    pm_mod = pytest.importorskip("colmap4d.point_map")
    monkeypatch.setenv("HOLOLAB_HOME", str(tmp_path / "node-state"))
    library_identity.cache_clear()

    # 1) Legacy point_map model with empty points3D.bin -> point_source == "point_map"
    poses = [(1, [1.0, 0.0, 0.0, 0.0], [0.0, 0.0, 0.0], "f1.png")]
    rgb = np.full((4, 4, 3), [7, 88, 199], dtype=np.uint8)
    root_pm = tmp_path / "w" / "wf" / "pm_only"
    sparse_pm = _write_minimal_colmap_model(
        root_pm,
        poses=poses,
        times={1: 123_000_000},
        points3d_count=0,
        width=4,
        height=4,
        rgb_images={"f1.png": rgb},
    )
    xyz = np.zeros((4, 4, 3), dtype="<f4")
    xyz[..., 0] = 1.5
    xyz[..., 1] = -0.5
    xyz[..., 2] = 4.0
    pm_mod.write_point_map(sparse_pm, 1, xyz, meters_per_unit=1.0)

    # 2) Standard points3D model that ALSO has point_maps.json -> standard points3D wins!
    root_std = tmp_path / "w" / "wf" / "std_wins"
    sparse_std = _write_minimal_colmap_model(
        root_std,
        poses=poses,
        times={1: 123_000_000},
        points3d_count=5,
        width=4,
        height=4,
        rgb_images={"f1.png": rgb},
    )
    pm_mod.write_point_map(sparse_std, 1, xyz, meters_per_unit=1.0)

    with TestClient(create_fileserver_app(workspace_root=tmp_path)) as http:
        meta_pm = http.get("/_format/colmap4d/w/wf/pm_only?part=metadata").json()["result"]
        assert meta_pm["point_source"] == "point_map"
        assert meta_pm["dense_image_count"] == 1

        frame_pm = http.get(
            "/_format/colmap4d/w/wf/pm_only?part=frame&image_ids=1&max_points=100"
        ).json()["result"]
        assert frame_pm["source"] == "point_map"
        assert frame_pm["shown"] == 16
        assert frame_pm["color_source"] == "images"
        by_name = {f["name"]: base64.b64decode(f["base64"]) for f in frame_pm["files"]}
        pts = _decode_points3d_bin(by_name["points3D.bin"])
        assert np.allclose(pts[0][1:4], [1.5, -0.5, 4.0], atol=1e-5)
        assert pts[0][4:7] == (7, 88, 199)
        assert set(_decode_points_t_bin(by_name["points_t.bin"]).values()) == {123_000_000}

        meta_std = http.get("/_format/colmap4d/w/wf/std_wins?part=metadata").json()["result"]
        assert meta_std["point_source"] == "points3d"
        assert meta_std["points3d_count"] == 5


def test_missing_ray_depth_sdk_reports_actionable_diagnostic_and_bounds(tmp_path, monkeypatch):
    pytest.importorskip("colmap4d.preview")
    monkeypatch.setenv("HOLOLAB_HOME", str(tmp_path / "node-state"))
    library_identity.cache_clear()

    poses = [(1, [1.0, 0.0, 0.0, 0.0], [0.0, 0.0, 0.0], "f1.png")]
    root = tmp_path / "w" / "wf" / "missing_sdk"
    sparse = _write_minimal_colmap_model(root, poses=poses, points3d_count=0, width=4, height=4)
    (sparse / "ray_grid.json").write_text("{}", encoding="utf-8")

    # Force colmap4d.ray_depth import failure.
    with patch.dict(sys.modules, {"colmap4d.ray_depth": None}):
        library_identity.cache_clear()
        with TestClient(create_fileserver_app(workspace_root=tmp_path)) as http:
            meta = http.get("/_format/colmap4d/w/wf/missing_sdk?part=metadata").json()["result"]
            assert meta["point_source"] == "none"
            assert "colmap4d.ray_depth" in (meta["dense_diagnostic"] or "")

            r503 = http.get(
                "/_format/colmap4d/w/wf/missing_sdk?part=frame&image_ids=1&source=ray_grid_depth"
            )
            assert r503.status_code == 503
            assert "colmap4d.ray_depth" in r503.json()["detail"]

            # Transport bounds checks.
            assert http.get("/_format/colmap4d/w/wf/missing_sdk?part=frame").status_code == 422
            too_many = ",".join(str(i) for i in range(1, 40))
            assert (
                http.get(
                    f"/_format/colmap4d/w/wf/missing_sdk?part=frame&image_ids={too_many}"
                ).status_code
                == 422
            )
            assert (
                http.get(
                    "/_format/colmap4d/w/wf/missing_sdk?part=frame&image_ids=1&stream=true"
                ).status_code
                == 422
            )
            assert (
                http.get("/_format/colmap4d/w/wf/missing_sdk?part=frame&image_ids=999").status_code
                == 404
            )


def test_rgb_resolution_mismatch_and_multicam_budget_and_depth_invalidation(tmp_path, monkeypatch):
    pytest.importorskip("colmap4d.preview")
    monkeypatch.setenv("HOLOLAB_HOME", str(tmp_path / "node-state"))
    library_identity.cache_clear()

    # Synchronized 2-cam frame at t = 500ms; depth is 4x4 while RGB PNG is 8x8 (2x resolution).
    poses = [
        (1, [1.0, 0.0, 0.0, 0.0], [0.0, 0.0, 0.0], "c1.png"),
        (2, [1.0, 0.0, 0.0, 0.0], [1.0, 0.0, 0.0], "c2.png"),
    ]
    img1 = np.zeros((8, 8, 3), dtype=np.uint8)
    img1[:4, :4] = [255, 0, 0]
    img1[4:, 4:] = [0, 255, 0]
    img2 = np.full((8, 8, 3), [0, 0, 255], dtype=np.uint8)
    root = tmp_path / "w" / "wf" / "rig_rd"
    sparse = _write_minimal_colmap_model(
        root,
        poses=poses,
        times={1: 500_000_000, 2: 500_000_000},
        points3d_count=0,
        width=4,
        height=4,
        rgb_images={"c1.png": img1, "c2.png": img2},
    )
    depth_dir = sparse / "depth_maps"
    depth_dir.mkdir()
    d1_file = depth_dir / "1.npy"
    d1_file.write_bytes(b"v1")

    depths = {
        1: np.full((4, 4), 2.0, dtype=np.float32),
        2: np.full((4, 4), 3.0, dtype=np.float32),
    }
    rays = {
        1: np.broadcast_to(np.array([0.0, 0.0, 1.0], dtype=np.float32), (4, 4, 3)).copy(),
        2: np.broadcast_to(np.array([0.0, 0.0, 1.0], dtype=np.float32), (4, 4, 3)).copy(),
    }
    calls: list[tuple[str, int]] = []
    fake_rd = _make_fake_ray_depth_module(
        per_image_depth=depths, per_image_rays=rays, call_log=calls
    )

    with patch.dict(sys.modules, {"colmap4d.ray_depth": fake_rd}):
        library_identity.cache_clear()
        with TestClient(create_fileserver_app(workspace_root=tmp_path)) as http:
            r = http.get("/_format/colmap4d/w/wf/rig_rd?part=frame&image_ids=1,2&max_points=100")
            assert r.status_code == 200
            res = r.json()["result"]
            assert res["image_ids"] == [1, 2]
            assert res["shown"] == 32
            assert res["timed_points"] == 32
            by_name = {f["name"]: base64.b64decode(f["base64"]) for f in res["files"]}
            pts = _decode_points3d_bin(by_name["points3D.bin"])
            # First pixel of cam1 (0,0) maps into top-left red quadrant of 8x8 RGB; last pixel of cam1 (3,3) into green.
            assert pts[0][4:7] == (255, 0, 0)
            assert pts[15][4:7] == (0, 255, 0)
            # Cam2 pixel maps to blue and world x = 0 - 1 = -1.
            assert pts[16][4:7] == (0, 0, 255)
            assert np.allclose(pts[16][1:4], [-1.0, 0.0, 3.0], atol=1e-5)

            # Mutating depth_maps/1.npy invalidates cache and recomputes.
            calls.clear()
            depths[1] = np.full((4, 4), 5.0, dtype=np.float32)
            d1_file.write_bytes(b"v2-updated")
            r2 = http.get("/_format/colmap4d/w/wf/rig_rd?part=frame&image_ids=1,2&max_points=100")
            assert r2.status_code == 200
            assert calls == [("read_image_ray_depth", 1), ("read_image_ray_depth", 2)]
            pts2 = _decode_points3d_bin(
                base64.b64decode(
                    next(
                        f["base64"]
                        for f in r2.json()["result"]["files"]
                        if f["name"] == "points3D.bin"
                    )
                )
            )
            assert np.allclose(pts2[0][1:4], [0.0, 0.0, 5.0], atol=1e-5)


def test_real_ray_depth_sdk_end_to_end_both_encodings_crop_rgb_and_c4dep_invalidation(
    tmp_path, monkeypatch
):
    """End-to-end test against the REAL colmap4d.ray_depth SDK (zero mocks)."""
    pytest.importorskip("colmap4d.preview")
    rd = pytest.importorskip("colmap4d.ray_depth")
    pm_mod = pytest.importorskip("colmap4d.point_map")
    monkeypatch.setenv("HOLOLAB_HOME", str(tmp_path / "node-state"))
    library_identity.cache_clear()

    # 3 frames (first=1, middle=2, last=3) with non-trivial poses:
    # Frame 1: z_normalized + z_depth, identity pose, identity PixelDomain (6x4)
    # Frame 2: unit_xyz + ray_distance, 90 deg Z rotation + translation, cropped PixelDomain on 12x8 source RGB
    # Frame 3: z_normalized + z_depth, shifted translation, identity PixelDomain (6x4)
    s = math.sqrt(0.5)
    poses = [
        (1, [1.0, 0.0, 0.0, 0.0], [0.0, 0.0, 0.0], "f1.png"),
        (2, [s, 0.0, 0.0, s], [1.0, 2.0, 3.0], "f2.png"),
        (3, [1.0, 0.0, 0.0, 0.0], [-2.0, 0.5, -1.0], "f3.png"),
    ]
    times = {1: 0, 2: 80_000_000, 3: 160_000_000}

    # Build RGB images: f1 & f3 are 6x4; f2 is 12x8 with distinct right-bottom crop quadrant
    img1 = np.zeros((4, 6, 3), dtype=np.uint8)
    for y in range(4):
        for x in range(6):
            img1[y, x] = [50, y * 40, x * 30]
    img2 = np.zeros((8, 12, 3), dtype=np.uint8)
    img2[:4, :6] = [10, 10, 10]
    img2[4:8, 6:12] = [200, 100, 50]  # crop region: x in [6,12), y in [4,8)
    img3 = np.full((4, 6, 3), [33, 66, 99], dtype=np.uint8)

    root = tmp_path / "w" / "wf" / "real_rd"
    sparse = _write_minimal_colmap_model(
        root,
        poses=poses,
        times=times,
        points3d_count=0,
        width=6,
        height=4,
        rgb_images={"f1.png": img1, "f2.png": img2, "f3.png": img3},
    )
    # Update camera 2 source dimensions to 12x8 to match cropped PixelDomain
    (sparse / "cameras.txt").write_text(
        "1 PINHOLE 6 4 10.0 10.0 3.0 2.0\n"
        "2 PINHOLE 12 8 20.0 20.0 6.0 4.0\n"
        "3 PINHOLE 6 4 10.0 10.0 3.0 2.0\n",
        encoding="utf-8",
    )

    # Also write a legacy point_map for frame 1 to prove ray_grid_depth takes precedence over point_map!
    pm_mod.write_point_map(sparse, 1, np.ones((4, 6, 3), dtype="<f4"), meters_per_unit=1.0)

    # Construct real camera-local XYZ grids and decompose via real SDK local_xyz_to_ray_depth
    gt_local: dict[int, np.ndarray] = {}
    for iid in (1, 2, 3):
        xyz = np.zeros((4, 6, 3), dtype=np.float32)
        for y in range(4):
            for x in range(6):
                z = float(iid + 1.0) + 0.05 * x + 0.02 * y
                xyz[y, x] = [(x - 2.5) * 0.2 * z, (y - 1.5) * 0.2 * z, z]
        gt_local[iid] = xyz

    # Frame 1: z_normalized + z_depth with 1 invalid pixel at (0, 0)
    mask1 = np.ones((4, 6), dtype=bool)
    mask1[0, 0] = False
    r1, d1, v1, _ = rd.local_xyz_to_ray_depth(
        gt_local[1], ray_encoding="z_normalized", depth_kind="z_depth", valid_mask=mask1
    )
    dom1 = rd.PixelDomain.identity(6, 4)
    rd.write_ray_grid(
        sparse,
        ray_grid_id="cam_1",
        binding=rd.RayGridBinding(scope="camera", camera_id=1),
        pixel_domain=dom1,
        rays=r1,
        ray_encoding="z_normalized",
        valid_mask=v1,
    )
    rd.write_depth_map(
        sparse,
        image_id=1,
        camera_id=1,
        ray_grid_id="cam_1",
        depth_kind="z_depth",
        pixel_domain=dom1,
        values=d1,
        valid_mask=v1,
    )

    # Frame 2: unit_xyz + ray_distance + cropped PixelDomain on 12x8 source RGB
    r2, d2, v2, _ = rd.local_xyz_to_ray_depth(
        gt_local[2], ray_encoding="unit_xyz", depth_kind="ray_distance"
    )
    dom2 = rd.PixelDomain.cropped_and_resized(
        6, 4, 12, 8, crop_x=6.0, crop_y=4.0, crop_w=6.0, crop_h=4.0
    )
    rd.write_ray_grid(
        sparse,
        ray_grid_id="cam_2_crop",
        binding=rd.RayGridBinding(scope="image", camera_id=2, image_id=2),
        pixel_domain=dom2,
        rays=r2,
        ray_encoding="unit_xyz",
    )
    rd.write_depth_map(
        sparse,
        image_id=2,
        camera_id=2,
        ray_grid_id="cam_2_crop",
        depth_kind="ray_distance",
        pixel_domain=dom2,
        values=d2,
        valid_mask=v2,
    )

    # Frame 3: z_normalized + z_depth
    r3, d3, _v3, _ = rd.local_xyz_to_ray_depth(
        gt_local[3], ray_encoding="z_normalized", depth_kind="z_depth"
    )
    dom3 = rd.PixelDomain.identity(6, 4)
    rd.write_ray_grid(
        sparse,
        ray_grid_id="cam_3",
        binding=rd.RayGridBinding(scope="camera", camera_id=3),
        pixel_domain=dom3,
        rays=r3,
        ray_encoding="z_normalized",
    )
    rd.write_depth_map(
        sparse,
        image_id=3,
        camera_id=3,
        ray_grid_id="cam_3",
        depth_kind="z_depth",
        pixel_domain=dom3,
        values=d3,
    )

    with (
        patch.object(rd, "read_image_ray_depth", wraps=rd.read_image_ray_depth) as spy_read,
        TestClient(create_fileserver_app(workspace_root=tmp_path)) as http,
    ):
        # 1) metadata uses zero-dep manifests ONLY (0 binary .c4ray/.c4dep reads!), prefers ray_grid_depth over point_map
        meta = http.get("/_format/colmap4d/w/wf/real_rd?part=metadata").json()["result"]
        assert meta["point_source"] == "ray_grid_depth"
        assert meta["points3d_count"] == 0
        assert meta["dense_image_count"] == 3
        assert meta["dense_sources"] == ["ray_grid_depth", "point_map"]
        assert spy_read.call_count == 0

        # 2) First, middle, last frame reconstruction + exact coordinates, colors, real times
        for iid, expected_t, expected_count in [
            (1, 0, 23),
            (2, 80_000_000, 24),
            (3, 160_000_000, 24),
        ]:
            r = http.get(
                f"/_format/colmap4d/w/wf/real_rd?part=frame&image_ids={iid}&max_points=100"
            )
            assert r.status_code == 200, r.text
            res = r.json()["result"]
            assert res["source"] == "ray_grid_depth"
            assert res["shown"] == expected_count
            assert res["timed_points"] == expected_count
            assert res["color_source"] == "images"

            by_name = {f["name"]: base64.b64decode(f["base64"]) for f in res["files"]}
            pts = _decode_points3d_bin(by_name["points3D.bin"])
            pt_times = _decode_points_t_bin(by_name["points_t.bin"])
            assert set(pt_times.values()) == {expected_t}

            # Verify exact world XYZ & RGB
            if iid == 1:
                # pixel (x=1, y=0) is index 0 because (0, 0) is masked invalid
                assert np.allclose(pts[0][1:4], gt_local[1][0, 1], atol=1e-5)
                assert pts[0][4:7] == (50, 0, 30)
            elif iid == 2:
                # Cropped PixelDomain maps into right-bottom quadrant [200, 100, 50]
                assert pts[0][4:7] == (200, 100, 50)
                expected_w2 = rd.local_xyz_to_world_xyz(
                    gt_local[2][0, 0], [s, 0.0, 0.0, s], [1.0, 2.0, 3.0]
                )
                assert np.allclose(pts[0][1:4], expected_w2, atol=1e-4)
            else:
                expected_w3 = rd.local_xyz_to_world_xyz(
                    gt_local[3][0, 0], [1.0, 0.0, 0.0, 0.0], [-2.0, 0.5, -1.0]
                )
                assert np.allclose(pts[0][1:4], expected_w3, atol=1e-5)
                assert pts[0][4:7] == (33, 66, 99)

        assert spy_read.call_count == 3

        # 3) Cache hit on frame 2 does not call SDK again
        r2_hit = http.get("/_format/colmap4d/w/wf/real_rd?part=frame&image_ids=2&max_points=100")
        assert r2_hit.status_code == 200
        assert spy_read.call_count == 3

        # 4) Updating frame 2's .c4dep binary file in place invalidates ONLY frame 2 (not frame 1!)
        d2_new = d2 + 10.0
        rd.write_depth_map_file(
            sparse / "depth_maps" / "image_2.c4dep",
            image_id=2,
            camera_id=2,
            ray_grid_id="cam_2_crop",
            depth_kind="ray_distance",
            values=d2_new,
            valid_mask=v2,
        )
        r1_still_hit = http.get(
            "/_format/colmap4d/w/wf/real_rd?part=frame&image_ids=1&max_points=100"
        )
        assert r1_still_hit.status_code == 200
        assert spy_read.call_count == 3  # Frame 1 stayed cached!

        r2_updated = http.get(
            "/_format/colmap4d/w/wf/real_rd?part=frame&image_ids=2&max_points=100"
        )
        assert r2_updated.status_code == 200
        assert spy_read.call_count == 4  # Frame 2 recomputed!
        assert r2_updated.content != r2_hit.content

        # 5) Rewriting depth_maps.json manifest also safely invalidates cached frames.
        rd.write_depth_map(
            sparse,
            image_id=2,
            camera_id=2,
            ray_grid_id="cam_2_crop",
            depth_kind="ray_distance",
            pixel_domain=dom2,
            values=d2_new + 1.0,
            valid_mask=v2,
        )
        r2_manifest_updated = http.get(
            "/_format/colmap4d/w/wf/real_rd?part=frame&image_ids=2&max_points=100"
        )
        assert r2_manifest_updated.status_code == 200
        assert spy_read.call_count == 5
        assert r2_manifest_updated.content != r2_updated.content
