from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

from hololab.gateway.handle_summary import summarize_handle
from hololab.gateway.handles import Handle
from hololab.gateway.tag_viewers import infer_preview_for_output
from hololab.type_registry import registry

sys.path.insert(0, "/cloud/cloud-ssd1/Kiri4DGS/packages/k4d_format")
from k4d_format import K4DModel, write_k4d


def test_k4d_builtin_type_registered_and_summarized(tmp_path: Path) -> None:
    registry.refresh()
    t = registry.get("k4d")
    assert t is not None
    assert t.declaration["preview"]["viewer"] == "k4d"
    assert ".k4d" in t.declaration["dispatch"]["suffixes"]
    assert "k4d" in t.declaration["dispatch"]["tags"]

    preview = infer_preview_for_output(None, ["k4d"], storage="file")
    assert preview is not None and preview.viewer == "k4d"

    model = K4DModel(
        means=np.zeros((10, 3), np.float32),
        quats=np.tile([1.0, 0.0, 0.0, 0.0], (10, 1)).astype(np.float32),
        log_scales=np.full((10, 3), -3.0, np.float32),
        opacity_logits=np.zeros((10,), np.float32),
        times=np.linspace(0.0, 1.0, 10, dtype=np.float32),
        log_sigma_t=np.full((10,), -1.0, np.float32),
        color_mode="sh_gsplat",
        color_dc=np.zeros((10, 3), np.float32),
        sh_rest=np.zeros((10, 45), np.float32),
        sh_degree=3,
        color_clamp="nonnegative",
        motion_linear=np.ones((10, 3), np.float32) * 0.1,
        cull_mode="marginal_t",
        cull_threshold=0.05,
        timeline={
            "units": "seconds",
            "clock_domain": "hololab_clocksync_server_epoch",
            "model_origin_ns": "1795750274402236317",
            "playback_window": [0.02, 1.82],
            "time_origin_seconds": 0.02,
            "time_span_seconds": 1.80,
            "nominal_fps": 30.0,
            "n_frames": 50,
            "reference_timestamps_ns": None,
            "playback_camera": "cam0",
        },
        provenance={"source_format": "ftgspp_gaussians_pt"},
    )
    out = tmp_path / "sample.k4d"
    write_k4d(out, model, chunk_gaussians=4)

    handle = Handle(
        handle_id="h-k4d-1",
        node_id="n1",
        storage="file",
        tags=["k4d"],
        path=str(out),
        output_port_name="k4d",
    )
    summary = summarize_handle(handle)
    assert summary["kind"] == "k4d"
    f = summary["fields"]
    assert f["gaussian_count"] == 10
    assert f["magic_hex"] == "0x3144344b"
    assert f["motion_degree"] == 1
    assert f["has_omega"] is False
    assert f["has_gate"] is False
    assert f["appearance_mode"] == "sh_gsplat"
    assert f["time_units"] == "seconds"
    assert f["clock_domain"] == "hololab_clocksync_server_epoch"
    assert f["group_count"] == 3

    # Suffix-based dispatch also resolves k4d without explicit tag
    handle_untagged = Handle(
        handle_id="h-k4d-2",
        node_id="n1",
        storage="file",
        tags=[],
        path=str(out),
        output_port_name="file",
    )
    summary_untagged = summarize_handle(handle_untagged)
    assert summary_untagged["kind"] == "k4d"
    assert summary_untagged["fields"]["gaussian_count"] == 10

    # Corrupt file reports clean error rather than crashing
    bad = tmp_path / "corrupt.k4d"
    bad.write_bytes(b"BAD!0000000000000000")
    bad_handle = Handle(
        handle_id="h-k4d-bad",
        node_id="n1",
        storage="file",
        tags=["k4d"],
        path=str(bad),
        output_port_name="k4d",
    )
    bad_summary = summarize_handle(bad_handle)
    assert bad_summary["kind"] == "k4d"
    assert "error" in bad_summary["fields"]
