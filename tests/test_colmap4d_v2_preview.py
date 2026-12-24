"""Tests for HoloLab format_preview support of canonical colmap4d.v2 + legacy v1 compatibility."""

from __future__ import annotations

import base64
import json
import struct
from pathlib import Path

import numpy as np
import pytest
from colmap4d.point_map import PointMapMeta, write_point_map_file, write_point_maps_manifest
from colmap4d.ray_depth import PixelDomain
from colmap4d.v2 import (
    CameraV2,
    ImageV2,
    ManifestV2,
    ModelV2,
    Point3DV2,
    write_v2_model,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hololab.node.format_preview import mount_format_previews


def _make_app(root: Path) -> TestClient:
    app = FastAPI()

    def resolve(sub: str) -> Path | None:
        candidate = (root / sub).resolve()
        try:
            candidate.relative_to(root.resolve())
        except ValueError:
            return None
        return candidate

    mount_format_previews(app, resolve)
    return TestClient(app)


def _decode_wire_file(files: list[dict], name: str) -> bytes:
    for f in files:
        if f["name"] == name:
            return base64.b64decode(f["base64"])
    raise KeyError(name)


def test_v2_stage2_prefers_points3d_over_temporary_point_map(tmp_path: Path):
    model_dir = tmp_path / "stage2"
    m = ModelV2(
        manifest=ManifestV2(
            clock_domain="cam_clock",
            time_convention="mid_exposure",
            extra={"pi4_stage": "stage2_segment_track"},
        )
    )
    m.add_camera(
        CameraV2(
            camera_id=1,
            width=4,
            height=4,
            intrinsics_kind="parametric",
            model="PINHOLE",
            params=(4.0, 4.0, 2.0, 2.0),
        )
    )
    m.add_image(
        ImageV2(
            image_id=1,
            camera_id=1,
            name="f0.jpg",
            registered=True,
            qvec=(1.0, 0.0, 0.0, 0.0),
            tvec=(0.0, 0.0, 0.0),
            time_ns=5_000_000_000,
            point_map_id=1,
        )
    )
    m.add_point3d(
        Point3DV2(
            point3d_id=7,
            xyz=(1.25, -0.5, 3.0),
            rgb=(200, 100, 50),
            error=0.1,
            time_ns=5_000_000_000,
            track_id=1,
        )
    )
    write_v2_model(model_dir, m)
    # Also attach a temporary point_map (like Stage 2); viewer MUST prefer points3D!
    xyz = np.ones((4, 4, 3), dtype=np.float32) * 99.0
    pm_rel = "point_maps/image_1.c4pm"
    write_point_map_file(
        model_dir / pm_rel,
        image_id=1,
        camera_id=1,
        fields=("X", "Y", "Z"),
        xyz=xyz,
        dtype="float32",
    )
    write_point_maps_manifest(
        model_dir,
        {
            1: PointMapMeta(
                image_id=1,
                camera_id=1,
                path=pm_rel,
                fields=("X", "Y", "Z"),
                pixel_domain=PixelDomain.identity(4, 4, pixel_convention="integer_center"),
                dtype="float32",
                time_source="inherit_image",
            )
        },
    )

    client = _make_app(tmp_path)
    r_meta = client.get("/_format/colmap4d/stage2?part=metadata")
    assert r_meta.status_code == 200
    meta = r_meta.json()["result"]
    assert meta["format"] == "colmap4d.v2"
    assert meta["point_source"] == "points3d"
    assert meta["points3d_count"] == 1
    assert meta["tracks_count"] == 1

    # Legacy /sparse/0 URL alias must also resolve cleanly to stage2 without 404.
    r_alias = client.get("/_format/colmap4d/stage2/sparse/0?part=metadata")
    assert r_alias.status_code == 200
    assert r_alias.json()["result"]["point_source"] == "points3d"

    r_pts = client.get("/_format/colmap4d/stage2?part=points&stream=true&budget=100")
    assert r_pts.status_code == 200
    chunks = [json.loads(line) for line in r_pts.text.splitlines() if line.strip()]
    assert len(chunks) == 1
    assert chunks[0]["shown"] == 1
    assert chunks[0]["total"] == 1
    raw_p3d = _decode_wire_file(chunks[0]["files"], "points3D.bin")
    cnt = struct.unpack_from("<Q", raw_p3d, 0)[0]
    assert cnt == 1
    pid, x, y, z = struct.unpack_from("<Qddd", raw_p3d, 8)
    assert pid == 7
    assert pytest.approx((x, y, z)) == (1.25, -0.5, 3.0)


def test_v2_geometry_stage_point_map_preview(tmp_path: Path):
    model_dir = tmp_path / "geom_v2"
    m = ModelV2(
        manifest=ManifestV2(
            clock_domain="geom_clock",
            time_convention="mid_exposure",
        )
    )
    m.add_camera(
        CameraV2(
            camera_id=1,
            width=4,
            height=4,
            intrinsics_kind="parametric",
            model="PINHOLE",
            params=(4.0, 4.0, 2.0, 2.0),
        )
    )
    m.add_image(
        ImageV2(
            image_id=1,
            camera_id=1,
            name="f0.jpg",
            registered=True,
            qvec=(1.0, 0.0, 0.0, 0.0),
            tvec=(0.0, 0.0, 0.0),
            time_ns=7_000_000_000,
            point_map_id=1,
        )
    )
    write_v2_model(model_dir, m)
    xyz = np.zeros((4, 4, 3), dtype=np.float32)
    xyz[..., 2] = 2.5
    pm_rel = "point_maps/image_1.c4pm"
    write_point_map_file(
        model_dir / pm_rel,
        image_id=1,
        camera_id=1,
        fields=("X", "Y", "Z"),
        xyz=xyz,
        dtype="float32",
    )
    write_point_maps_manifest(
        model_dir,
        {
            1: PointMapMeta(
                image_id=1,
                camera_id=1,
                path=pm_rel,
                fields=("X", "Y", "Z"),
                pixel_domain=PixelDomain.identity(4, 4, pixel_convention="integer_center"),
                dtype="float32",
                time_source="inherit_image",
            )
        },
    )

    client = _make_app(tmp_path)
    r_meta = client.get("/_format/colmap4d/geom_v2?part=metadata")
    assert r_meta.status_code == 200
    meta = r_meta.json()["result"]
    assert meta["format"] == "colmap4d.v2"
    assert meta["point_source"] == "point_map"
    assert meta["dense_time_sync_status"] == "synchronized"

    r_pts = client.get("/_format/colmap4d/geom_v2?part=points&stream=true&budget=16")
    assert r_pts.status_code == 200
    chunks = [json.loads(line) for line in r_pts.text.splitlines() if line.strip()]
    assert chunks[-1]["done"] is True
    assert chunks[-1]["shown"] == 16
    raw_pt = _decode_wire_file(chunks[0]["files"], "points_t.bin")
    assert struct.unpack_from("<Q", raw_pt, 0)[0] == 16
    _, t_ns = struct.unpack_from("<Qq", raw_pt, 8)
    assert t_ns == 7_000_000_000


def test_v2_unposed_stage1_preview(tmp_path: Path):
    model_dir = tmp_path / "stage1"
    m = ModelV2(
        manifest=ManifestV2(
            clock_domain="s1_clock",
            time_convention="mid_exposure",
            extra={"pi4_window_segment": {"segment_index": 1, "segment_count": 3}},
        )
    )
    m.add_camera(
        CameraV2(
            camera_id=1,
            width=640,
            height=480,
            intrinsics_kind="parametric",
            model="PINHOLE",
            params=(500.0, 500.0, 320.0, 240.0),
        )
    )
    m.add_image(
        ImageV2(
            image_id=1,
            camera_id=1,
            name="v0/f001.jpg",
            registered=False,
            qvec=None,
            tvec=None,
            time_ns=123_000_000,
        )
    )
    write_v2_model(model_dir, m)

    client = _make_app(tmp_path)
    r_meta = client.get("/_format/colmap4d/stage1?part=metadata")
    assert r_meta.status_code == 200
    assert r_meta.json()["result"]["point_source"] == "none"
    assert r_meta.json()["result"]["dense_diagnostic"] is None

    r_cams = client.get("/_format/colmap4d/stage1?part=cameras")
    assert r_cams.status_code == 200
    cams_res = r_cams.json()["result"]
    assert cams_res["camera_bounds"] is None
    raw_imgs = _decode_wire_file(cams_res["files"], "images.bin")
    assert struct.unpack_from("<Q", raw_imgs, 0)[0] == 0
    tmeta = json.loads(_decode_wire_file(cams_res["files"], "time_meta.json").decode("utf-8"))
    assert tmeta["has_poses"] is False
    assert len(tmeta["unposed_images"]) == 1
    assert tmeta["unposed_images"][0]["name"] == "v0/f001.jpg"
    assert tmeta["unposed_images"][0]["time_ns"] == 123_000_000


def test_v2_five_table_sensors_custom_paths_and_cache_invalidation(tmp_path: Path):
    from colmap4d.v2 import SensorV2

    model_dir = tmp_path / "five_table_posed"
    m = ModelV2(
        manifest=ManifestV2(
            clock_domain="station_clock",
            time_convention="mid_exposure",
            tables={
                "cameras": "sub/cams.bin",
                "images": "sub/imgs.bin",
                "points3D": "sub/pts.bin",
                "tracks": "sub/trks.bin",
                "sensors": "sub/sens.bin",
            },
        )
    )
    m.add_sensor(SensorV2(sensor_id=0, name="camA"))
    m.add_sensor(SensorV2(sensor_id=1, name="camA"))
    for cid in (1, 2, 3):
        m.add_camera(
            CameraV2(
                camera_id=cid,
                width=320,
                height=240,
                intrinsics_kind="parametric",
                model="PINHOLE",
                params=(300.0 + cid, 300.0 + cid, 160.0, 120.0),
            )
        )
    m.add_image(
        ImageV2(
            image_id=1,
            camera_id=1,
            name="f0.jpg",
            registered=True,
            qvec=(1.0, 0.0, 0.0, 0.0),
            tvec=(0.0, 0.0, 0.0),
            time_ns=1796885594299494813,
            sensor_id=0,
        )
    )
    m.add_image(
        ImageV2(
            image_id=2,
            camera_id=2,
            name="f1.jpg",
            registered=True,
            qvec=(1.0, 0.0, 0.0, 0.0),
            tvec=(1.0, 0.0, 0.0),
            time_ns=1796885594549337912,
            sensor_id=1,
        )
    )
    m.add_image(
        ImageV2(
            image_id=3,
            camera_id=3,
            name="f2.jpg",
            registered=True,
            qvec=(1.0, 0.0, 0.0, 0.0),
            tvec=(2.0, 0.0, 0.0),
            time_ns=1796885594798164738,
            sensor_id=None,
        )
    )
    write_v2_model(model_dir, m)

    client = _make_app(tmp_path)
    r_meta = client.get("/_format/colmap4d/five_table_posed?part=metadata")
    assert r_meta.status_code == 200
    meta = r_meta.json()["result"]
    assert meta["has_sensors_table"] is True
    assert meta["sensors_count"] == 2
    assert meta["cameras_count"] == 3

    r_cam = client.get("/_format/colmap4d/five_table_posed?part=cameras")
    assert r_cam.status_code == 200
    tmeta = json.loads(_decode_wire_file(r_cam.json()["result"]["files"], "time_meta.json"))
    assert tmeta["sensors_count"] == 2
    assert tmeta["cameras_count"] == 3
    assert tmeta["unattributed_image_count"] == 1
    assert tmeta["sensors"] == [
        {"sensor_id": 0, "name": "camA", "image_count": 1},
        {"sensor_id": 1, "name": "camA", "image_count": 1},
    ]
    assert tmeta["time_range_ns_str"] == ["1796885594299494813", "1796885594798164738"]

    # Mutate custom-path sensors table -> cache must automatically invalidate!
    m.add_sensor(SensorV2(sensor_id=2, name="camB"))
    write_v2_model(model_dir, m, overwrite=True)
    r_meta2 = client.get("/_format/colmap4d/five_table_posed?part=metadata")
    assert r_meta2.status_code == 200
    assert r_meta2.json()["result"]["sensors_count"] == 3


def test_v2_tracks_endpoint_caching_and_invalidation(tmp_path: Path):
    model_dir = tmp_path / "tracked_v2"
    m = ModelV2(manifest=ManifestV2(clock_domain="cam_clock", time_convention="mid_exposure"))
    m.add_camera(
        CameraV2(
            camera_id=1,
            width=640,
            height=480,
            intrinsics_kind="parametric",
            model="PINHOLE",
            params=(500.0, 500.0, 320.0, 240.0),
        )
    )
    m.add_image(
        ImageV2(
            image_id=1,
            camera_id=1,
            name="f0.jpg",
            registered=True,
            qvec=(1.0, 0.0, 0.0, 0.0),
            tvec=(0.0, 0.0, 0.0),
            time_ns=1_000_000_000,
        )
    )
    for i in range(3):
        m.add_point3d(
            Point3DV2(
                point3d_id=10 + i,
                xyz=(float(i), 0.0, 2.0),
                rgb=(100, 150, 200),
                error=0.1,
                time_ns=1_000_000_000 + i * 10_000_000,
                track_id=5,
            )
        )
    write_v2_model(model_dir, m)

    client = _make_app(tmp_path)
    r1 = client.get("/_format/colmap4d/tracked_v2?part=tracks")
    assert r1.status_code == 200
    body = r1.json()
    assert body["format"] == "colmap4d"
    assert body["part"] == "tracks"
    res = body["result"]
    assert res["total_tracks"] == 1
    assert res["shown_tracks"] == 1
    assert res["segment_run_count"] == 1
    assert res["shown_vertices"] == 3
    raw = _decode_wire_file(res["files"], "tracks_preview.bin")
    assert raw[:8] == b"C4TP0001"

    # Mutate tracks/points -> FormatPreviewCache must invalidate and reflect 2 tracks
    for i in range(2):
        m.add_point3d(
            Point3DV2(
                point3d_id=20 + i,
                xyz=(0.0, float(i), 3.0),
                rgb=(220, 80, 40),
                error=0.1,
                time_ns=1_000_000_000 + i * 10_000_000,
                track_id=6,
            )
        )
    write_v2_model(model_dir, m, overwrite=True)
    r2 = client.get("/_format/colmap4d/tracked_v2?part=tracks")
    assert r2.status_code == 200
    assert r2.json()["result"]["total_tracks"] == 2
    assert r2.json()["result"]["shown_vertices"] == 5


def _decode_points3d_ids(raw_points: bytes) -> set[int]:
    cnt = struct.unpack_from("<Q", raw_points, 0)[0]
    off = 8
    ids = set()
    for _ in range(cnt):
        pid = struct.unpack_from("<Q", raw_points, off)[0]
        off += 43
        tlen = struct.unpack_from("<Q", raw_points, off)[0]
        off += 8 + tlen * 8
        ids.add(pid)
    return ids


def test_v2_track_first_streamed_points_match_tracks_and_cache_invalidation(tmp_path: Path):
    """Verify streamed part=points, non-stream part=points, and part=tracks share the EXACT same
    track-first selection over FastAPI endpoints, preserve untracked points in mixed models,
    and invalidate cleanly when tracks/points change."""
    model_dir = tmp_path / "tracked_over_budget"
    m = ModelV2(manifest=ManifestV2(clock_domain="cam_clock", time_convention="mid_exposure"))
    m.add_camera(
        CameraV2(
            camera_id=1,
            width=640,
            height=480,
            intrinsics_kind="parametric",
            model="PINHOLE",
            params=(500.0, 500.0, 320.0, 240.0),
        )
    )
    m.add_image(
        ImageV2(
            image_id=1,
            camera_id=1,
            name="f0.jpg",
            registered=True,
            qvec=(1.0, 0.0, 0.0, 0.0),
            tvec=(0.0, 0.0, 0.0),
            time_ns=1_000_000_000,
        )
    )
    tid_to_pids: dict[int, set[int]] = {}
    for tid in range(1, 16):
        tid_to_pids[tid] = set()
        for step in range(8):
            pid = tid * 100 + step
            tid_to_pids[tid].add(pid)
            m.add_point3d(
                Point3DV2(
                    point3d_id=pid,
                    xyz=(float(tid), float(step) * 0.1, 2.0),
                    rgb=(100, 150, 200),
                    error=0.1,
                    time_ns=1_000_000_000 + step * 10_000_000,
                    track_id=tid,
                )
            )
    write_v2_model(model_dir, m)

    client = _make_app(tmp_path)
    # 15 tracks x 8 points = 120 points; budget=40 -> exact 5 whole tracks (40 points)
    r_trk = client.get("/_format/colmap4d/tracked_over_budget?part=tracks&budget=40")
    assert r_trk.status_code == 200
    trk_res = r_trk.json()["result"]
    assert trk_res["sampled"] is True
    assert trk_res["shown_tracks"] == 5
    assert trk_res["shown_vertices"] == 40
    raw_trk = _decode_wire_file(trk_res["files"], "tracks_preview.bin")
    run_cnt = struct.unpack_from("<I", raw_trk, 20)[0]
    off = 56
    selected_tids = set()
    for _ in range(run_cnt):
        tid, cnt, _, _, _, _ = struct.unpack_from("<QIBBBB", raw_trk, off)
        off += 16 + cnt * 20
        selected_tids.add(tid)
    expected_pids = set().union(*(tid_to_pids[t] for t in selected_tids))

    # Streamed part=points (exact Viewer path)
    r_stream = client.get(
        "/_format/colmap4d/tracked_over_budget?part=points&stream=true&budget=40&chunk=12"
    )
    assert r_stream.status_code == 200
    streamed_pids = set()
    chunks = [json.loads(line) for line in r_stream.text.splitlines() if line.strip()]
    assert chunks[-1]["done"] is True
    assert chunks[-1]["shown"] == 40
    assert chunks[-1]["total"] == 120
    for ch in chunks:
        streamed_pids.update(_decode_points3d_ids(_decode_wire_file(ch["files"], "points3D.bin")))
    assert streamed_pids == expected_pids

    # Non-stream part=points matches streamed part=points & part=tracks 1-to-1
    r_json = client.get("/_format/colmap4d/tracked_over_budget?part=points&budget=40")
    assert r_json.status_code == 200
    json_pids = _decode_points3d_ids(
        _decode_wire_file(r_json.json()["result"]["files"], "points3D.bin")
    )
    assert json_pids == expected_pids

    # Explicit pagination (offset/limit) stays unaffected
    r_page = client.get("/_format/colmap4d/tracked_over_budget?part=points&offset=0&limit=10")
    assert r_page.status_code == 200
    assert (
        len(
            _decode_points3d_ids(
                _decode_wire_file(r_page.json()["result"]["files"], "points3D.bin")
            )
        )
        == 10
    )

    # Mutate tracks/points -> cache invalidates for BOTH part=points and part=tracks
    for step in range(8):
        m.add_point3d(
            Point3DV2(
                point3d_id=9900 + step,
                xyz=(99.0, float(step), 2.0),
                rgb=(255, 0, 0),
                error=0.1,
                time_ns=1_000_000_000 + step * 10_000_000,
                track_id=99,
            )
        )
    write_v2_model(model_dir, m, overwrite=True)
    r_stream2 = client.get(
        "/_format/colmap4d/tracked_over_budget?part=points&stream=true&budget=40&chunk=12"
    )
    assert r_stream2.status_code == 200
    chunks2 = [json.loads(line) for line in r_stream2.text.splitlines() if line.strip()]
    assert chunks2[-1]["total"] == 128


def test_v2_preview_avoids_full_images_table_decode_for_points_and_metadata(
    tmp_path: Path, monkeypatch
):
    """Stage 2 v2 models with large images.bin must not decode points2D during capability probe."""
    from colmap4d.v2 import Point2DV2
    from colmap4d.v2 import binary as v2_bin

    model_dir = tmp_path / "stage2_heavy_images"
    long_name = "v001/" + ("a" * 600) + ".jpg"
    m = ModelV2(
        manifest=ManifestV2(
            clock_domain="hololab_clocksync_server_epoch",
            time_convention="mid_exposure",
            extra={"pi4_stage": "stage2_segment_track"},
        )
    )
    m.add_camera(
        CameraV2(
            camera_id=1,
            width=4,
            height=4,
            intrinsics_kind="parametric",
            model="PINHOLE",
            params=(4.0, 4.0, 2.0, 2.0),
        )
    )
    m.add_point3d(
        Point3DV2(
            point3d_id=7,
            xyz=(1.25, -0.5, 3.0),
            rgb=(200, 100, 50),
            error=0.1,
            time_ns=5_000_000_000,
            track_id=1,
        )
    )
    m.add_image(
        ImageV2(
            image_id=1,
            camera_id=1,
            name=long_name,
            registered=True,
            qvec=(1.0, 0.0, 0.0, 0.0),
            tvec=(0.1, 0.2, 0.3),
            time_ns=5_000_000_000,
            point_map_id=1,
            points2D=[Point2DV2(x=1.0, y=2.0, point3d_id=7)],
        )
    )
    write_v2_model(model_dir, m)

    xyz = np.ones((4, 4, 3), dtype=np.float32) * 2.0
    pm_rel = "point_maps/image_1.c4pm"
    write_point_map_file(
        model_dir / pm_rel,
        image_id=1,
        camera_id=1,
        fields=("X", "Y", "Z"),
        xyz=xyz,
        dtype="float32",
    )
    write_point_maps_manifest(
        model_dir,
        {
            1: PointMapMeta(
                image_id=1,
                camera_id=1,
                path=pm_rel,
                fields=("X", "Y", "Z"),
                pixel_domain=PixelDomain.identity(4, 4, pixel_convention="integer_center"),
                dtype="float32",
                time_source="inherit_image",
            )
        },
    )

    real_read_table_file = v2_bin.read_table_file

    def guarded_read_table_file(path, table, *args, **kwargs):
        if table == "images":
            raise AssertionError("Full images.bin table decode must not run for preview probes")
        return real_read_table_file(path, table, *args, **kwargs)

    monkeypatch.setattr(v2_bin, "read_table_file", guarded_read_table_file)

    client = _make_app(tmp_path)

    # part=metadata still resolves dense point_map time sync using header-only image read.
    r_meta = client.get("/_format/colmap4d/stage2_heavy_images?part=metadata")
    assert r_meta.status_code == 200
    meta = r_meta.json()["result"]
    assert meta["point_source"] == "points3d"
    assert meta["points3d_count"] == 1
    assert meta["dense_sources"] == ["point_map"]
    assert meta["dense_image_count"] == 1
    assert meta["dense_time_sync_status"] == "synchronized"
    assert meta["dense_clock_domains"] == ["hololab_clocksync_server_epoch"]

    # part=points&stream=true must skip dense probing completely when points3D is non-empty.
    import hololab.node.colmap4d_dense_preview as dense_mod

    def fail_probe(*args, **kwargs):
        raise AssertionError("_probe_unified_point_maps must not run for part=points with points3D")

    monkeypatch.setattr(dense_mod, "_probe_unified_point_maps", fail_probe)
    r_pts = client.get("/_format/colmap4d/stage2_heavy_images?part=points&stream=true&budget=100")
    assert r_pts.status_code == 200
    chunks = [json.loads(line) for line in r_pts.text.splitlines() if line.strip()]
    assert chunks[-1]["done"] is True
    assert chunks[-1]["shown"] == 1
    assert chunks[-1]["total"] == 1


def test_v2_tracks_sampled_and_full_modes_json_and_raw(tmp_path: Path):
    """Verify part=tracks tracks_mode=sampled/max_tracks and tracks_mode=all in JSON & raw binary,
    ensuring separate cache keys, zero truncation in full mode, and validation errors."""
    model_dir = tmp_path / "tracked_modes"
    m = ModelV2(manifest=ManifestV2(clock_domain="cam_clock", time_convention="mid_exposure"))
    m.add_camera(
        CameraV2(
            camera_id=1,
            width=640,
            height=480,
            intrinsics_kind="parametric",
            model="PINHOLE",
            params=(500.0, 500.0, 320.0, 240.0),
        )
    )
    m.add_image(
        ImageV2(
            image_id=1,
            camera_id=1,
            name="f0.jpg",
            registered=True,
            qvec=(1.0, 0.0, 0.0, 0.0),
            tvec=(0.0, 0.0, 0.0),
            time_ns=1_000_000_000,
        )
    )
    for tid in range(1, 21):
        for step in range(10):
            m.add_point3d(
                Point3DV2(
                    point3d_id=tid * 100 + step,
                    xyz=(float(tid), float(step), 2.0),
                    rgb=(90, 130, 210),
                    error=0.1,
                    time_ns=1_000_000_000 + step * 10_000_000,
                    track_id=tid,
                )
            )
    write_v2_model(model_dir, m)

    client = _make_app(tmp_path)

    # Sampled JSON with max_tracks=6 (even with tiny budget=5, keeps all 6*10=60 vertices!)
    r_samp = client.get(
        "/_format/colmap4d/tracked_modes?part=tracks&tracks_mode=sampled&max_tracks=6&budget=5"
    )
    assert r_samp.status_code == 200
    s_res = r_samp.json()["result"]
    assert s_res["mode"] == "sampled"
    assert s_res["sampled"] is True
    assert s_res["max_tracks"] == 6
    assert s_res["total_tracks"] == 20
    assert s_res["shown_tracks"] == 6
    assert s_res["shown_vertices"] == 60

    # Full JSON must not collide with cached sampled response and must return all 20 tracks untruncated
    r_all = client.get("/_format/colmap4d/tracked_modes?part=tracks&tracks_mode=all&budget=5")
    assert r_all.status_code == 200
    a_res = r_all.json()["result"]
    assert a_res["mode"] == "all"
    assert a_res["sampled"] is False
    assert a_res["total_tracks"] == 20
    assert a_res["shown_tracks"] == 20
    assert a_res["shown_vertices"] == 200

    # Raw binary endpoints (sampled & all) return exact C4TP0001 bytes + honest headers
    r_raw_s = client.get(
        "/_format/colmap4d/tracked_modes?part=tracks&tracks_mode=sampled&max_tracks=6&raw=true"
    )
    assert r_raw_s.status_code == 200
    assert r_raw_s.headers["content-type"].startswith("application/octet-stream")
    assert r_raw_s.headers["x-hololab-tracks-mode"] == "sampled"
    assert r_raw_s.headers["x-hololab-tracks-sampled"] == "true"
    assert r_raw_s.headers["x-hololab-tracks-total"] == "20"
    assert r_raw_s.headers["x-hololab-tracks-shown"] == "6"
    assert r_raw_s.content == _decode_wire_file(s_res["files"], "tracks_preview.bin")

    # Default tracks_mode=sampled (omitted max_tracks) must advertise default cap 4096
    # and return all 20 tracks unsampled since 20 < 4096
    from hololab.node import format_preview as fp_mod

    assert fp_mod.DEFAULT_MAX_TRACKS == 4096
    r_raw_default = client.get(
        "/_format/colmap4d/tracked_modes?part=tracks&tracks_mode=sampled&raw=true"
    )
    assert r_raw_default.status_code == 200
    assert r_raw_default.headers["x-hololab-tracks-max"] == "4096"
    assert r_raw_default.headers["x-hololab-tracks-sampled"] == "false"
    assert r_raw_default.headers["x-hololab-tracks-shown"] == "20"

    r_raw_a = client.get("/_format/colmap4d/tracked_modes?part=tracks&tracks_mode=all&raw=true")
    assert r_raw_a.status_code == 200
    assert r_raw_a.headers["x-hololab-tracks-mode"] == "all"
    assert r_raw_a.headers["x-hololab-tracks-sampled"] == "false"
    assert r_raw_a.headers["x-hololab-tracks-total"] == "20"
    assert r_raw_a.headers["x-hololab-tracks-shown"] == "20"
    assert r_raw_a.content == _decode_wire_file(a_res["files"], "tracks_preview.bin")

    # Validation guards
    assert (
        client.get(
            "/_format/colmap4d/tracked_modes?part=tracks&tracks_mode=all&max_tracks=10"
        ).status_code
        == 422
    )
    assert (
        client.get(
            "/_format/colmap4d/tracked_modes?part=points&tracks_mode=all&max_tracks=10"
        ).status_code
        == 422
    )
    assert (
        client.get("/_format/colmap4d/tracked_modes?part=cameras&tracks_mode=all").status_code
        == 422
    )
    assert client.get("/_format/colmap4d/tracked_modes?part=points&raw=true").status_code == 422

    # Streamed part=points with tracks_mode=sampled&max_tracks=6 MUST match part=tracks 1-to-1
    r_pts_s = client.get(
        "/_format/colmap4d/tracked_modes?part=points&stream=true&tracks_mode=sampled&max_tracks=6&budget=5&chunk=25"
    )
    assert r_pts_s.status_code == 200
    pts_s_chunks = [json.loads(line) for line in r_pts_s.text.splitlines() if line.strip()]
    assert pts_s_chunks[-1]["done"] is True
    assert pts_s_chunks[-1]["tracks_mode"] == "sampled"
    assert pts_s_chunks[-1]["sampled_tracks"] is True
    assert pts_s_chunks[-1]["total_tracks"] == 20
    assert pts_s_chunks[-1]["selected_tracks"] == 6
    assert pts_s_chunks[-1]["shown"] == 60
    assert pts_s_chunks[-1]["total"] == 200

    # Parse actual Point3D IDs from streamed sampled points and verify 1-to-1 match with sampled tracks
    import struct

    def _extract_point3d_ids(chunks):
        ids = set()
        for ch in chunks:
            raw = _decode_wire_file(ch["files"], "points3D.bin")
            count = struct.unpack_from("<Q", raw, 0)[0]
            off = 8
            for _ in range(count):
                pid = struct.unpack_from("<Q", raw, off)[0]
                off += 8 + 24 + 3 + 8
                tlen = struct.unpack_from("<Q", raw, off)[0]
                off += 8 + tlen * 8
                ids.add(pid)
        return ids

    def _extract_track_ids(tracks_bin: bytes):
        run_count = struct.unpack_from("<I", tracks_bin, 20)[0]
        off = 56
        tids = set()
        for _ in range(run_count):
            tid, nverts = struct.unpack_from("<QI", tracks_bin, off)
            off += 16 + nverts * 20
            tids.add(tid)
        return tids

    sampled_track_ids = _extract_track_ids(r_raw_s.content)
    assert len(sampled_track_ids) == 6
    sampled_pids = _extract_point3d_ids(pts_s_chunks)
    expected_sampled_pids = {tid * 100 + step for tid in sampled_track_ids for step in range(10)}
    assert sampled_pids == expected_sampled_pids  # ZERO unselected track points!

    # Streamed part=points with tracks_mode=all MUST return all 200 points (no 200k/budget truncation)
    r_pts_a = client.get(
        "/_format/colmap4d/tracked_modes?part=points&stream=true&tracks_mode=all&budget=5&chunk=70"
    )
    assert r_pts_a.status_code == 200
    pts_a_chunks = [json.loads(line) for line in r_pts_a.text.splitlines() if line.strip()]
    assert pts_a_chunks[-1]["done"] is True
    assert pts_a_chunks[-1]["tracks_mode"] == "all"
    assert pts_a_chunks[-1]["sampled_tracks"] is False
    assert pts_a_chunks[-1]["selected_tracks"] == 20
    assert pts_a_chunks[-1]["shown"] == 200
    assert pts_a_chunks[-1]["total"] == 200
    all_pids = _extract_point3d_ids(pts_a_chunks)
    assert all_pids == {tid * 100 + step for tid in range(1, 21) for step in range(10)}
