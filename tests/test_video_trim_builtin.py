"""Automated contract, boundary, and real-FFmpeg verification for builtin/video-trim@0.1.0."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from hololab.bundled import load_bundled_packs, verified_record
from hololab.manifest import load_manifest
from hololab.manifest.render import RenderContext, render_manifest

PACK_DIR = Path(__file__).resolve().parents[1] / "hololab" / "builtin_packs" / "video-trim@0.1.0"
SCRIPT = PACK_DIR / "video_trim.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("builtin_video_trim_0_1_0", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ffmpeg(*args: object) -> None:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *map(str, args)],
        check=True,
    )


def _ffprobe(path: Path) -> dict:
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        text=True,
    )
    return json.loads(out)


def _frame_pts(path: Path) -> list[dict]:
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "frame=pts_time,duration_time",
            "-of",
            "json",
            str(path),
        ],
        text=True,
    )
    return json.loads(out)["frames"]


def _decode_rgb_frames(path: Path) -> list[tuple[int, int, int]]:
    """Decode every frame and return its center-pixel RGB tuple."""
    from PIL import Image

    info = _ffprobe(path)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    w, h = int(v["width"]), int(v["height"])
    raw = subprocess.check_output(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(path),
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ]
    )
    frame_size = w * h * 3
    assert len(raw) % frame_size == 0
    pixels: list[tuple[int, int, int]] = []
    for offset in range(0, len(raw), frame_size):
        img = Image.frombytes("RGB", (w, h), raw[offset : offset + frame_size])
        pixels.append(img.getpixel((w // 2, h // 2)))
    return pixels


def _make_color_segments_video(
    path: Path,
    *,
    fps: int = 30,
    with_audio: bool = True,
    ts_offset: float = 0.0,
    gop: int | None = None,
    metadata: dict[str, str] | None = None,
) -> Path:
    """Create a 4-second video: [0,1)=red, [1,2)=green, [2,3)=blue, [3,4)=yellow."""
    cmd: list[object] = [
        "-f",
        "lavfi",
        "-i",
        f"color=c=red:s=160x120:r={fps}:d=1",
        "-f",
        "lavfi",
        "-i",
        f"color=c=green:s=160x120:r={fps}:d=1",
        "-f",
        "lavfi",
        "-i",
        f"color=c=blue:s=160x120:r={fps}:d=1",
        "-f",
        "lavfi",
        "-i",
        f"color=c=yellow:s=160x120:r={fps}:d=1",
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=4"]
    cmd += [
        "-filter_complex",
        "[0:v][1:v][2:v][3:v]concat=n=4:v=1:a=0[v]",
        "-map",
        "[v]",
    ]
    if with_audio:
        cmd += ["-map", "4:a"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-threads", "1"]
    if gop is not None:
        cmd += ["-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0"]
    if with_audio:
        cmd += ["-c:a", "aac", "-b:a", "128k"]
    if ts_offset:
        cmd += ["-output_ts_offset", str(ts_offset)]
    if metadata:
        for k, v in metadata.items():
            cmd += ["-metadata", f"{k}={v}"]
    if with_audio:
        cmd += ["-metadata:s:a:0", "language=eng"]
    cmd.append(path)
    _ffmpeg(*cmd)
    return path


def test_manifest_bundled_identity_and_render() -> None:
    manifest_path = PACK_DIR / "manifest.yaml"
    manifest, _ = load_manifest(manifest_path)

    assert manifest.name == "builtin/video-trim"
    assert manifest.version == "0.1.0"
    assert manifest.category == ["basic", "editing", "video-trim"]
    assert manifest.arrayable is True
    assert manifest.runtime.mode == "host"
    assert manifest.runtime.gpu.required is False
    assert manifest.requires is not None
    assert manifest.requires.packages == ["ffmpeg"]

    assert manifest.inputs["video"].tags == ["video-source"]
    assert manifest.inputs["video"].storage.value == "dir"
    assert manifest.outputs["video"].tags == ["video-source"]
    assert manifest.outputs["video"].storage.value == "dir"

    assert manifest.params["start_seconds"].default == 0
    assert manifest.params["start_seconds"].min == 0
    assert manifest.params["end_seconds"].default == 0
    assert manifest.params["end_seconds"].min == 0
    assert manifest.params["end_seconds"].optional is True

    # Schema validation rejects invalid values and allows optional None on end_seconds.
    manifest.params["end_seconds"].validate_scalar_value("end_seconds", None)
    for bad in (-0.1, float("nan"), float("inf"), True, "1.0"):
        with pytest.raises(ValueError):
            manifest.params["start_seconds"].validate_scalar_value("start_seconds", bad)
        with pytest.raises(ValueError):
            manifest.params["end_seconds"].validate_scalar_value("end_seconds", bad)

    # Verify bundled index.json code_sha256 and discovery.
    rec = verified_record(manifest_path)
    assert rec["origin"] == "bundled"
    assert rec["sha256"]
    assert any(
        p.manifest.name == "builtin/video-trim" and p.manifest.version == "0.1.0"
        for p in load_bundled_packs()
    )

    # Verify Jinja arg rendering for explicit, default, and null/omitted end_seconds.
    for params, expected_end in (
        ({"start_seconds": 1.25, "end_seconds": 3.5}, "3.5"),
        ({"start_seconds": 0, "end_seconds": 0}, "0"),
        ({"start_seconds": 0, "end_seconds": None}, ""),
        ({"start_seconds": 0}, ""),
    ):
        rendered = render_manifest(
            manifest,
            RenderContext(
                inputs={"video": "/in/vid"},
                outputs={"video": "/out/vid"},
                params=params,
                pack_dir=str(PACK_DIR),
            ),
        )
        assert rendered.python_args == [
            "--input",
            "/in/vid",
            "--output",
            "/out/vid",
            "--start-seconds",
            str(params["start_seconds"]),
            "--end-seconds",
            expected_end,
        ]


def test_arrayable_workflow_wiring_compatibility() -> None:
    from hololab.gateway.workflows import (
        GraphEdge,
        GraphNode,
        InputPortView,
        OutputPortView,
        PackHandle,
        WorkflowGraph,
        effective_output_dim_labels,
        effective_output_tags,
    )

    manifest, _ = load_manifest(PACK_DIR / "manifest.yaml")
    source_pack = PackHandle(
        inputs={},
        outputs={
            "videos_dir": OutputPortView(tags=("video-source",), arrayed=True, dim_labels=("cam",))
        },
    )
    trim_pack = PackHandle(
        arrayable=manifest.arrayable,
        inputs={"video": InputPortView(tags=("video-source",), arrayed=False, required=True)},
        outputs={"video": OutputPortView(tags=("video-source",), arrayed=False)},
    )
    nodes = [
        GraphNode(id="src", algorithm_name="builtin/video-array-source", algorithm_version="0.2.0"),
        GraphNode(
            id="trim",
            algorithm_name=manifest.name,
            algorithm_version=manifest.version,
            arrayed_toggle=True,
        ),
    ]
    graph = WorkflowGraph(
        nodes=nodes,
        edges=[
            GraphEdge(
                id="e1",
                source="src",
                sourceHandle="videos_dir",
                target="trim",
                targetHandle="video",
            )
        ],
    )
    byid = {n.id: n for n in nodes}
    packs = {
        ("builtin/video-array-source", "0.2.0"): source_pack,
        (manifest.name, manifest.version): trim_pack,
    }
    assert effective_output_tags(nodes[1], trim_pack, "video", graph, byid, packs) == [
        "video-source"
    ]
    assert effective_output_dim_labels(nodes[1], trim_pack, "video", graph, byid, packs) == ["cam"]


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (-0.001, 0),
        (-5, 2),
        (0, -1),
        (2.0, 2.0),
        (3.5, 1.0),
        (float("nan"), 2.0),
        (0.0, float("inf")),
        (0.0, float("-inf")),
        (True, 2.0),
        (0.0, False),
        ("not-a-number", 2.0),
        (0.0, "bad"),
    ],
)
def test_validate_time_range_rejects_invalid_inputs(start, end) -> None:
    vt = _load_module()
    with pytest.raises(ValueError):
        vt.validate_time_range(start, end)


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="ffmpeg and ffprobe required",
)
def test_accurate_trim_pixels_audio_metadata_and_source_immutable(tmp_path: Path) -> None:
    vt = _load_module()
    src = _make_color_segments_video(
        tmp_path / "src.mp4",
        fps=30,
        with_audio=True,
        gop=120,  # single keyframe at t=0: proves accurate re-encode, not keyframe snap
        metadata={
            "title": "Trim Test Title",
            "comment": "Keep Metadata",
            "creation_time": "2025-05-06T07:08:09Z",
        },
    )
    src_sha_before = hashlib.sha256(src.read_bytes()).hexdigest()

    # Stage inside a video-source handle directory with symlink + hidden marker.
    handle_dir = tmp_path / "handle"
    handle_dir.mkdir()
    (handle_dir / "input.mp4").symlink_to(src)
    (handle_dir / ".hololab-done").touch()

    out_dir = tmp_path / "trimmed"
    out_file = vt.trim_video(handle_dir, out_dir, start_seconds=1.0, end_seconds=3.0)
    assert out_file == out_dir / "output.mp4"
    assert out_file.is_file()
    assert not (out_dir / ".encoding.mp4").exists()

    # Source file must never be altered.
    assert hashlib.sha256(src.read_bytes()).hexdigest() == src_sha_before

    info = _ffprobe(out_file)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    a = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert int(v["width"]) == 160
    assert int(v["height"]) == 120
    assert v["r_frame_rate"] == "30/1"
    assert v["avg_frame_rate"] == "30/1"
    assert int(v["nb_frames"]) == 60
    assert abs(float(v["duration"]) - 2.0) < 0.02
    assert abs(float(v["start_time"])) < 0.01
    assert a["codec_name"] == "aac"
    assert int(a["sample_rate"]) == 48000
    assert abs(float(a["duration"]) - 2.0) < 0.05

    # Metadata preserved.
    fmt_tags = info["format"].get("tags", {})
    assert fmt_tags.get("title") == "Trim Test Title"
    assert fmt_tags.get("comment") == "Keep Metadata"
    assert str(fmt_tags.get("creation_time", "")).startswith("2025-05-06T07:08:09")
    assert a.get("tags", {}).get("language") == "eng"

    # Pixel verification: [1.0, 2.0) is green, [2.0, 3.0) is blue (neither red nor yellow!).
    rgb = _decode_rgb_frames(out_file)
    assert len(rgb) == 60
    r0, g0, b0 = rgb[0]
    assert g0 > 100 and r0 < 40 and b0 < 40, f"expected green first frame, got {rgb[0]}"
    rl, gl, bl = rgb[-1]
    assert bl > 180 and rl < 40 and gl < 40, f"expected blue last frame, got {rgb[-1]}"

    # Sub-second non-keyframe cut [0.5, 1.25): 0.5s of red + 0.25s of green.
    sub_out = vt.trim_video(handle_dir, tmp_path / "sub", start_seconds=0.5, end_seconds=1.25)
    sub_rgb = _decode_rgb_frames(sub_out)
    assert len(sub_rgb) in (22, 23)
    assert sub_rgb[0][0] > 180 and sub_rgb[0][1] < 40, f"expected red at 0.5s, got {sub_rgb[0]}"
    assert sub_rgb[-1][1] > 100 and sub_rgb[-1][0] < 40, (
        f"expected green at 1.25s, got {sub_rgb[-1]}"
    )


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="ffmpeg and ffprobe required",
)
def test_defaults_full_video_open_end_and_clamp_past_end(tmp_path: Path) -> None:
    vt = _load_module()
    src = _make_color_segments_video(tmp_path / "src.mp4", fps=24, with_audio=False)

    # Defaults (0, 0) -> full 4.0s (96 frames), video-only compatibility.
    full_out = vt.trim_video(src, tmp_path / "full", start_seconds=0, end_seconds=0)
    full_info = _ffprobe(full_out)
    assert not any(s["codec_type"] == "audio" for s in full_info["streams"])
    fv = full_info["streams"][0]
    assert int(fv["nb_frames"]) == 96
    assert abs(float(fv["duration"]) - 4.0) < 0.02

    # Open end (start=2.0, end=None) -> [2.0, 4.0) = 48 frames.
    tail_out = vt.trim_video(src, tmp_path / "tail", start_seconds=2.0, end_seconds=None)
    tv = _ffprobe(tail_out)["streams"][0]
    assert int(tv["nb_frames"]) == 48
    assert abs(float(tv["duration"]) - 2.0) < 0.02

    # Clamp end past video duration (start=2.5, end=12.0) -> [2.5, 4.0) = 36 frames.
    clamp_out = vt.trim_video(src, tmp_path / "clamp", start_seconds=2.5, end_seconds=12.0)
    cv = _ffprobe(clamp_out)["streams"][0]
    assert int(cv["nb_frames"]) == 36
    assert abs(float(cv["duration"]) - 1.5) < 0.02


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="ffmpeg and ffprobe required",
)
def test_nonzero_timestamps_mkv_and_mpegts(tmp_path: Path) -> None:
    vt = _load_module()

    # 1. MKV with 5.0s PTS offset: format.duration is ~9.0s even though video is 4.0s!
    src_mkv = _make_color_segments_video(
        tmp_path / "nonzero.mkv", fps=30, with_audio=True, ts_offset=5.0
    )
    out_mkv = vt.trim_video(src_mkv, tmp_path / "out_mkv", start_seconds=1.0, end_seconds=2.5)
    mi = _ffprobe(out_mkv)
    mv = next(s for s in mi["streams"] if s["codec_type"] == "video")
    ma = next(s for s in mi["streams"] if s["codec_type"] == "audio")
    assert int(mv["nb_frames"]) == 45
    assert abs(float(mv["duration"]) - 1.5) < 0.02
    assert abs(float(mv["start_time"])) < 0.01
    assert abs(float(ma["duration"]) - 1.5) < 0.05
    rgb = _decode_rgb_frames(out_mkv)
    assert rgb[0][1] > 100 and rgb[0][0] < 40  # green at relative 1.0s
    assert rgb[-1][2] > 180 and rgb[-1][1] < 40  # blue at relative 2.5s

    # start_seconds=5.0 must fail on a 4.0s MKV (even though format.duration is 9.0s!).
    with pytest.raises(ValueError, match="less than input video duration"):
        vt.trim_video(src_mkv, tmp_path / "bad_mkv", start_seconds=5.0, end_seconds=6.0)

    # 2. MPEG-TS naturally starts at ~1.4s PTS.
    src_ts = _make_color_segments_video(tmp_path / "nonzero.ts", fps=25, with_audio=True)
    out_ts = vt.trim_video(src_ts, tmp_path / "out_ts", start_seconds=1.0, end_seconds=3.0)
    ti = _ffprobe(out_ts)
    tv = next(s for s in ti["streams"] if s["codec_type"] == "video")
    ta = next(s for s in ti["streams"] if s["codec_type"] == "audio")
    assert int(tv["nb_frames"]) == 50
    assert tv["r_frame_rate"] == "25/1"
    assert abs(float(tv["duration"]) - 2.0) < 0.05
    assert abs(float(ta["duration"]) - 2.0) < 0.06


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="ffmpeg and ffprobe required",
)
def test_vfr_preserves_frame_timestamps_without_dup_or_drop(tmp_path: Path) -> None:
    vt = _load_module()
    part1 = tmp_path / "p1.mkv"
    part2 = tmp_path / "p2.mkv"
    vfr_src = tmp_path / "vfr.mkv"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=128x96:rate=10:duration=2",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        part1,
    )
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=128x96:rate=30:duration=2",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        part2,
    )
    lst = tmp_path / "concat.txt"
    lst.write_text(f"file '{part1}'\nfile '{part2}'\n")
    _ffmpeg("-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", vfr_src)

    out = vt.trim_video(vfr_src, tmp_path / "out_vfr", start_seconds=1.0, end_seconds=3.0)
    frames = _frame_pts(out)
    # 1s @ 10fps (10 frames) + 1s @ 30fps (30 frames) = 40 frames.
    assert len(frames) == 40
    pts = [float(f["pts_time"]) for f in frames]
    deltas = [pts[i + 1] - pts[i] for i in range(len(pts) - 1)]
    assert all(math.isclose(d, 0.1, abs_tol=0.005) for d in deltas[:9])
    assert all(math.isclose(d, 1 / 30, abs_tol=0.005) for d in deltas[-25:])


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="ffmpeg and ffprobe required",
)
def test_audio_edge_cases_and_odd_resolution(tmp_path: Path) -> None:
    vt = _load_module()

    # 1. Audio ends at 1.5s while video is 4.0s; trimming [2.0, 3.5) succeeds as video-only.
    short_a = tmp_path / "short_a.mp4"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=128x96:rate=30:duration=4",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=48000:duration=1.5",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        short_a,
    )
    out_sa = vt.trim_video(short_a, tmp_path / "out_sa", start_seconds=2.0, end_seconds=3.5)
    sai = _ffprobe(out_sa)
    assert len(sai["streams"]) == 1 and sai["streams"][0]["codec_type"] == "video"
    assert int(sai["streams"][0]["nb_frames"]) == 45

    # 2. Delayed audio (starts at 1.5s); trimming [1.0, 3.0) preserves ~0.5s audio start offset.
    delayed_a = tmp_path / "delayed_a.mkv"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=128x96:rate=30:duration=4",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=48000:duration=2.5",
        "-filter_complex",
        "[1:a]asetpts=PTS+(1.5/TB)[a]",
        "-map",
        "0:v",
        "-map",
        "[a]",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        delayed_a,
    )
    out_da = vt.trim_video(delayed_a, tmp_path / "out_da", start_seconds=1.0, end_seconds=3.0)
    dai = _ffprobe(out_da)
    dv = next(s for s in dai["streams"] if s["codec_type"] == "video")
    da = next(s for s in dai["streams"] if s["codec_type"] == "audio")
    assert abs(float(dv["start_time"])) < 0.02
    assert 0.40 <= float(da["start_time"]) <= 0.56
    assert 1.44 <= float(da["duration"]) <= 1.60

    # 3. Odd dimensions (101x63) preserved exactly without cropping or padding.
    odd_src = tmp_path / "odd.mkv"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=c=blue:s=101x63:r=20:d=2",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv444p",
        odd_src,
    )
    out_odd = vt.trim_video(odd_src, tmp_path / "out_odd", start_seconds=0.5, end_seconds=1.5)
    ov = _ffprobe(out_odd)["streams"][0]
    assert int(ov["width"]) == 101
    assert int(ov["height"]) == 63
    assert int(ov["nb_frames"]) == 20


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="ffmpeg and ffprobe required",
)
def test_runtime_error_boundaries_and_stdlib_cli(tmp_path: Path) -> None:
    vt = _load_module()
    # Low-FPS (2 fps -> frames at 0.0, 0.5, 1.0, 1.5s) to test empty-window failure.
    low_fps = tmp_path / "low_fps.mp4"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=96x64:rate=2:duration=2",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=48000:duration=2",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        low_fps,
    )

    # start_seconds at/beyond duration -> clear error.
    with pytest.raises(ValueError, match="less than input video duration"):
        vt.trim_video(low_fps, tmp_path / "past", start_seconds=2.0, end_seconds=0)

    # Window [0.1, 0.4) falls strictly between frame 0 (0.0s) and frame 1 (0.5s) -> 0 frames.
    empty_out = tmp_path / "empty_window"
    with pytest.raises(ValueError, match="no video frames"):
        vt.trim_video(low_fps, empty_out, start_seconds=0.1, end_seconds=0.4)
    assert not (empty_out / "output.mp4").exists()

    # Non-overlapping output directory guard.
    handle = tmp_path / "h"
    handle.mkdir()
    (handle / "input.mp4").symlink_to(low_fps)
    with pytest.raises(ValueError, match="must not equal input directory"):
        vt.trim_video(handle, handle, start_seconds=0, end_seconds=1.0)

    # Missing/empty/multi-video directory errors.
    with pytest.raises(ValueError, match="does not exist"):
        vt.trim_video(tmp_path / "missing", tmp_path / "o1")
    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()
    with pytest.raises(ValueError, match="No supported video file"):
        vt.trim_video(empty_dir, tmp_path / "o2")
    two_dir = tmp_path / "two_dir"
    two_dir.mkdir()
    (two_dir / "a.mp4").symlink_to(low_fps)
    (two_dir / "b.mp4").symlink_to(low_fps)
    with pytest.raises(ValueError, match="Expected exactly one video"):
        vt.trim_video(two_dir, tmp_path / "o3")

    # Isolated stdlib-only CLI invocation (-I -S).
    cli_out = tmp_path / "cli_out"
    res = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            str(SCRIPT),
            "--input",
            str(handle),
            "--output",
            str(cli_out),
            "--start-seconds",
            "0.5",
            "--end-seconds",
            "1.5",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "[ITER 1/1]" in res.stdout
    assert (cli_out / "output.mp4").is_file()
    cv = next(s for s in _ffprobe(cli_out / "output.mp4")["streams"] if s["codec_type"] == "video")
    assert int(cv["nb_frames"]) == 2
