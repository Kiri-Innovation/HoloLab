#!/usr/bin/env python3
"""Bundled frame-accurate video trimmer for HoloLab (builtin/video-trim@0.1.0).

Trims an input video to the half-open interval ``[start_seconds, end_seconds)``
measured relative to the start of the input video (first video frame PTS = 0),
producing a new ``output.mp4`` without modifying the source.

Uses only the Python standard library plus ``ffmpeg`` / ``ffprobe`` on PATH.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any, NamedTuple

VIDEO_EXTENSIONS = frozenset(
    {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".ts", ".mts", ".m2ts"}
)

_UNKNOWN_COLOR_VALUES = frozenset({"", "unknown", "reserved", "unspecified"})
_VALID_COLOR_RANGES = frozenset({"tv", "pc", "mpeg", "jpeg"})


class MediaInfo(NamedTuple):
    video_index: int
    width: int
    height: int
    video_origin: float
    video_duration: float
    video_time_base: Fraction
    color_primaries: str | None
    color_trc: str | None
    colorspace: str | None
    color_range: str | None
    audio_index: int | None
    audio_start: float | None
    audio_end: float | None


def _require_tool(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise RuntimeError(f"Required executable {name!r} was not found on PATH")
    return found


def resolve_input_video(input_path: Path) -> Path:
    """Resolve a video-source directory or direct video file to a readable file."""
    path = Path(input_path)
    if not path.exists():
        raise ValueError(f"Input path does not exist: {path}")
    if path.is_file():
        return path.resolve()
    if not path.is_dir():
        raise ValueError(f"Input path is neither a file nor a directory: {path}")

    candidates = [
        entry
        for entry in sorted(path.iterdir(), key=lambda p: p.name)
        if not entry.name.startswith(".")
        and entry.is_file()
        and entry.suffix.lower() in VIDEO_EXTENSIONS
    ]
    if len(candidates) == 0:
        raise ValueError(f"No supported video file found in input directory: {path}")
    if len(candidates) > 1:
        names = ", ".join(p.name for p in candidates)
        raise ValueError(
            f"Expected exactly one video file in {path}; found {len(candidates)}: {names}"
        )
    return candidates[0].resolve()


def _parse_optional_float(value: Any, name: str, *, allow_empty: bool = False) -> float | None:
    if value is None:
        if allow_empty:
            return None
        raise ValueError(f"{name} is required")
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number, not a boolean")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            if allow_empty:
                return None
            raise ValueError(f"{name} must be a finite number, got empty string")
        try:
            parsed = float(text)
        except ValueError as exc:
            raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
    elif isinstance(value, (int, float)):
        parsed = float(value)
    else:
        raise ValueError(f"{name} must be a finite number, got {type(value).__name__}")
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return parsed


def validate_time_range(
    start_seconds: Any,
    end_seconds: Any,
) -> tuple[float, float | None]:
    """Validate and normalize ``(start_seconds, end_seconds)``.

    ``end_seconds`` of ``None``, empty string, or ``0`` means trim to the end of
    the input video and is returned as ``None``.
    """
    start = _parse_optional_float(start_seconds, "start_seconds", allow_empty=False)
    assert start is not None
    if start < 0.0:
        raise ValueError(f"start_seconds must be >= 0, got {start}")

    end = _parse_optional_float(end_seconds, "end_seconds", allow_empty=True)
    if end is not None:
        if end < 0.0:
            raise ValueError(f"end_seconds must be >= 0 (0 = end of video), got {end}")
        if end == 0.0:
            end = None
        elif end <= start:
            raise ValueError(f"end_seconds ({end}) must be greater than start_seconds ({start})")
    return start, end


def _parse_fraction(text: str | None) -> Fraction | None:
    if not text or "/" not in text:
        return None
    num_s, den_s = text.split("/", 1)
    try:
        num = int(num_s)
        den = int(den_s)
    except ValueError:
        return None
    if num <= 0 or den <= 0:
        return None
    return Fraction(num, den)


def _float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _run_ffprobe_json(ffprobe: str, args: list[str]) -> dict[str, Any]:
    proc = subprocess.run(
        [ffprobe, "-v", "error", *args, "-of", "json"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"exit code {proc.returncode}"
        raise RuntimeError(f"ffprobe failed: {detail}")
    return json.loads(proc.stdout)


def _probe_first_video_pts(
    ffprobe: str, video_path: Path, stream_index: int, tb: Fraction
) -> float | None:
    """Read the earliest PTS among the first few decoded video frames."""
    data = _run_ffprobe_json(
        ffprobe,
        [
            "-select_streams",
            str(stream_index),
            "-read_intervals",
            "%+#5",
            "-show_entries",
            "frame=pts,best_effort_timestamp,pts_time,best_effort_timestamp_time",
            str(video_path),
        ],
    )
    pts_values: list[float] = []
    for frame in data.get("frames", []):
        raw_pts = frame.get("best_effort_timestamp")
        if raw_pts is None:
            raw_pts = frame.get("pts")
        if raw_pts is not None:
            try:
                pts_values.append(float(Fraction(int(raw_pts)) * tb))
                continue
            except (TypeError, ValueError):
                pass
        for key in ("best_effort_timestamp_time", "pts_time"):
            val = _float_or_none(frame.get(key))
            if val is not None:
                pts_values.append(val)
                break
    return min(pts_values) if pts_values else None


def _probe_packet_span(
    ffprobe: str,
    video_path: Path,
    stream_index: int,
    tb: Fraction,
) -> tuple[float | None, float | None]:
    """Scan packet headers (no decoding) to obtain exact ``(min_pts, max_end)``."""
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            str(stream_index),
            "-show_entries",
            "packet=pts,dts,duration",
            "-of",
            "csv=p=0",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None, None
    min_pts: int | None = None
    max_pts: int | None = None
    max_end: int | None = None
    prev_pts: int | None = None
    last_delta: int | None = None

    for line in proc.stdout.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        pts_raw = parts[0] if parts[0] and parts[0] != "N/A" else parts[1]
        if not pts_raw or pts_raw == "N/A":
            continue
        try:
            pts = int(pts_raw)
        except ValueError:
            continue
        dur = 0
        if len(parts) >= 3 and parts[2] and parts[2] != "N/A":
            try:
                dur = max(0, int(parts[2]))
            except ValueError:
                dur = 0
        if min_pts is None or pts < min_pts:
            min_pts = pts
        if max_pts is None or pts > max_pts:
            if prev_pts is not None and pts > prev_pts:
                last_delta = pts - prev_pts
            prev_pts = pts
            max_pts = pts
        end = pts + dur
        if max_end is None or end > max_end:
            max_end = end

    if min_pts is None or max_end is None:
        return None, None
    # If container packets omit duration on the last packet, estimate from last delta.
    if max_pts is not None and max_end <= max_pts and last_delta and last_delta > 0:
        max_end = max_pts + last_delta
    return float(Fraction(min_pts) * tb), float(Fraction(max_end) * tb)


def _clean_color(value: Any, *, is_range: bool = False) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    if is_range:
        return cleaned if cleaned in _VALID_COLOR_RANGES else None
    return cleaned if cleaned and cleaned not in _UNKNOWN_COLOR_VALUES else None


def probe_media(video_path: Path) -> MediaInfo:
    """Inspect video/audio streams, timeline origin, duration, and color metadata."""
    ffprobe = _require_tool("ffprobe")
    data = _run_ffprobe_json(
        ffprobe,
        ["-show_format", "-show_streams", str(video_path)],
    )
    streams = data.get("streams", [])
    fmt = data.get("format", {})

    video_stream = next(
        (
            s
            for s in streams
            if s.get("codec_type") == "video"
            and not int((s.get("disposition") or {}).get("attached_pic") or 0)
        ),
        None,
    )
    if video_stream is None:
        raise ValueError(f"No video stream found in: {video_path}")

    v_index = int(video_stream["index"])
    width = int(video_stream.get("width") or 0)
    height = int(video_stream.get("height") or 0)
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid video dimensions ({width}x{height}) in: {video_path}")

    v_tb = _parse_fraction(video_stream.get("time_base")) or Fraction(1, 90000)

    # First decoded video frame PTS is the true t=0 origin of the input video.
    v_origin = _probe_first_video_pts(ffprobe, video_path, v_index, v_tb)
    if v_origin is None:
        v_origin = _float_or_none(video_stream.get("start_time"))
    if v_origin is None:
        v_origin = _float_or_none(fmt.get("start_time"))
    if v_origin is None:
        v_origin = 0.0

    # Stream duration is reliable for MP4/MOV/TS/AVI; MKV/WebM often omit
    # stream.duration and report format.duration = max_end_pts (including offset).
    v_duration = _float_or_none(video_stream.get("duration"))
    if v_duration is None or v_duration <= 0.0:
        pkt_start, pkt_end = _probe_packet_span(ffprobe, video_path, v_index, v_tb)
        if pkt_start is not None and pkt_end is not None and pkt_end > pkt_start:
            v_origin = min(v_origin, pkt_start) if v_origin is not None else pkt_start
            v_duration = pkt_end - v_origin
        else:
            fmt_dur = _float_or_none(fmt.get("duration"))
            fmt_start = _float_or_none(fmt.get("start_time")) or 0.0
            if fmt_dur is not None and fmt_dur > 0.0:
                fmt_name = str(fmt.get("format_name") or "").lower()
                if (
                    ("matroska" in fmt_name or "webm" in fmt_name)
                    and fmt_start > 0.0
                    and fmt_dur > fmt_start
                ):
                    v_duration = fmt_dur - fmt_start
                else:
                    v_duration = fmt_dur
    if v_duration is None or v_duration <= 0.0:
        raise ValueError(f"Could not determine a positive video duration for: {video_path}")

    # Pick the first decodable audio stream (skipping unknown/proprietary audio
    # tracks such as Apple Spatial Audio when another decodable track exists).
    audio_stream = next(
        (
            s
            for s in streams
            if s.get("codec_type") == "audio"
            and str(s.get("codec_name") or "").strip().lower() not in ("", "unknown")
        ),
        None,
    )
    a_index: int | None = None
    a_start: float | None = None
    a_end: float | None = None
    if audio_stream is not None:
        a_index = int(audio_stream["index"])
        a_tb = _parse_fraction(audio_stream.get("time_base")) or Fraction(1, 48000)
        a_start = _float_or_none(audio_stream.get("start_time"))
        a_dur = _float_or_none(audio_stream.get("duration"))
        if a_start is not None and a_dur is not None and a_dur > 0.0:
            a_end = a_start + a_dur
        else:
            pkt_a_start, pkt_a_end = _probe_packet_span(ffprobe, video_path, a_index, a_tb)
            if pkt_a_start is not None and pkt_a_end is not None and pkt_a_end > pkt_a_start:
                a_start, a_end = pkt_a_start, pkt_a_end
            else:
                # Fallback to video span if audio packet scan returned nothing.
                if a_start is None:
                    a_start = v_origin
                a_end = a_start + (a_dur if (a_dur and a_dur > 0.0) else v_duration)

    return MediaInfo(
        video_index=v_index,
        width=width,
        height=height,
        video_origin=v_origin,
        video_duration=v_duration,
        video_time_base=v_tb,
        color_primaries=_clean_color(video_stream.get("color_primaries")),
        color_trc=_clean_color(video_stream.get("color_transfer")),
        colorspace=_clean_color(video_stream.get("color_space")),
        color_range=_clean_color(video_stream.get("color_range"), is_range=True),
        audio_index=a_index,
        audio_start=a_start,
        audio_end=a_end,
    )


def _refine_timebase_filter(tb: Fraction) -> str | None:
    """Ensure video timebase has at least 1 kHz precision for sub-frame sync/VFR."""
    hz = tb.denominator / tb.numerator
    if hz >= 1000.0:
        return None
    if tb.numerator == 1:
        factor = math.ceil(1000 / tb.denominator)
        return f"settb=1/{tb.denominator * factor}"
    return "settb=1/90000"


def _check_non_overlapping_output(video_path: Path, input_root: Path, output_dir: Path) -> None:
    resolved_out = output_dir.resolve()
    resolved_src = video_path.resolve()
    resolved_in = input_root.resolve()
    if resolved_out == resolved_src or resolved_out == resolved_src.parent:
        raise ValueError(
            f"Output directory ({output_dir}) must not match the input video location ({video_path})"
        )
    if resolved_in.is_dir() and resolved_out == resolved_in:
        raise ValueError(
            f"Output directory ({output_dir}) must not equal input directory ({input_root})"
        )


def _audio_overlaps(info: MediaInfo, abs_start: float, abs_end: float | None) -> bool:
    if info.audio_index is None or info.audio_start is None or info.audio_end is None:
        return False
    eps = 1e-4
    if info.audio_end <= abs_start + eps:
        return False
    return not (abs_end is not None and info.audio_start >= abs_end - eps)


def _verify_output(output_file: Path) -> tuple[int, float]:
    ffprobe = _require_tool("ffprobe")
    data = _run_ffprobe_json(
        ffprobe,
        [
            "-select_streams",
            "v:0",
            "-count_packets",
            "-show_entries",
            "stream=nb_read_packets,nb_frames,duration:format=duration",
            str(output_file),
        ],
    )
    streams = data.get("streams", [])
    if not streams:
        raise ValueError("Requested time range produced no video frames")
    v = streams[0]
    count_raw = v.get("nb_frames") or v.get("nb_read_packets")
    frame_count = int(count_raw) if count_raw and str(count_raw).isdigit() else 0
    duration = _float_or_none(v.get("duration")) or _float_or_none(
        data.get("format", {}).get("duration")
    )
    if frame_count <= 0 or duration is None or duration <= 0.0:
        raise ValueError("Requested time range produced no video frames")
    return frame_count, duration


def trim_video(
    input_path: Path,
    output_dir: Path,
    start_seconds: float = 0.0,
    end_seconds: float | None = None,
) -> Path:
    """Trim ``input_path`` to ``[start_seconds, end_seconds)`` into ``output_dir/output.mp4``."""
    ffmpeg = _require_tool("ffmpeg")
    start, end = validate_time_range(start_seconds, end_seconds)

    input_root = Path(input_path)
    video_path = resolve_input_video(input_root)
    out_dir = Path(output_dir)
    _check_non_overlapping_output(video_path, input_root, out_dir)

    info = probe_media(video_path)
    if start >= info.video_duration:
        raise ValueError(
            f"start_seconds ({start:.6g}s) must be less than input video duration "
            f"({info.video_duration:.3f}s)"
        )

    effective_end = end
    if effective_end is not None and effective_end > info.video_duration:
        print(
            f"Note: end_seconds ({effective_end:.3f}s) exceeds input video duration "
            f"({info.video_duration:.3f}s); clamping to video end.",
            flush=True,
        )
        # Leave upper bound open so the last frame is not clipped by container duration rounding.
        effective_end = None

    abs_start = info.video_origin + start
    abs_end = (info.video_origin + effective_end) if effective_end is not None else None
    include_audio = _audio_overlaps(info, abs_start, abs_end)

    # Build video filtergraph in raw input PTS space (-copyts).
    v_steps: list[str] = []
    tb_filter = _refine_timebase_filter(info.video_time_base)
    if tb_filter:
        v_steps.append(tb_filter)

    trim_opts: list[str] = []
    # When start == 0, omit trim=start so fractional origin timestamps never drop frame 0.
    if start > 0.0:
        trim_opts.append(f"start={abs_start:.9f}")
    if abs_end is not None:
        trim_opts.append(f"end={abs_end:.9f}")
    if trim_opts:
        v_steps.append("trim=" + ":".join(trim_opts))
    v_steps.append(f"setpts=PTS-({abs_start:.9f}/TB)")
    v_filter = f"[0:{info.video_index}]" + ",".join(v_steps) + "[v]"

    filter_parts = [v_filter]
    maps = ["-map", "[v]"]

    if include_audio and info.audio_index is not None:
        atrim_opts = [f"start={abs_start:.9f}"]
        if abs_end is not None:
            atrim_opts.append(f"end={abs_end:.9f}")
        a_filter = (
            f"[0:{info.audio_index}]atrim="
            + ":".join(atrim_opts)
            + f",asetpts=PTS-({abs_start:.9f}/TB)[a]"
        )
        filter_parts.append(a_filter)
        maps += ["-map", "[a]"]
    elif info.audio_index is not None:
        print(
            "Note: input audio stream does not overlap the requested time range; "
            "writing video-only output.",
            flush=True,
        )

    # Preserve exact resolution: yuv420p for standard even dimensions, yuv444p
    # when width or height is odd so dimensions are never altered.
    pix_fmt = "yuv420p" if (info.width % 2 == 0 and info.height % 2 == 0) else "yuv444p"

    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "output.mp4"
    temporary = out_dir / ".encoding.mp4"
    if temporary.exists():
        temporary.unlink()

    cmd: list[str] = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-copyts",
        "-i",
        str(video_path),
        "-filter_complex",
        ";".join(filter_parts),
        *maps,
        "-map_metadata",
        "0",
        "-map_metadata:s:v:0",
        f"0:s:{info.video_index}",
    ]
    if include_audio and info.audio_index is not None:
        cmd += ["-map_metadata:s:a:0", f"0:s:{info.audio_index}"]

    cmd += [
        "-fps_mode",
        "passthrough",
        "-enc_time_base",
        "-1",
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "18",
        "-pix_fmt",
        pix_fmt,
    ]
    if info.color_primaries:
        cmd += ["-color_primaries", info.color_primaries]
    if info.color_trc:
        cmd += ["-color_trc", info.color_trc]
    if info.colorspace:
        cmd += ["-colorspace", info.colorspace]
    if info.color_range:
        cmd += ["-color_range", info.color_range]

    if include_audio and info.audio_index is not None:
        cmd += ["-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-an"]

    cmd += [
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(temporary),
    ]

    end_label = f"{effective_end:.3f}s" if effective_end is not None else "end"
    print(
        f"Trimming {video_path.name} [{start:.3f}s, {end_label}) "
        f"(duration={info.video_duration:.3f}s, origin={info.video_origin:.3f}s, "
        f"{info.width}x{info.height}, audio={'yes' if include_audio else 'no'})",
        flush=True,
    )

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            detail = proc.stderr.strip() or f"exit code {proc.returncode}"
            lowered = detail.lower()
            if (
                "received no packets" in lowered
                or "could not open encoder before eof" in lowered
                or "output file is empty" in lowered
            ):
                raise ValueError(
                    "Requested time range produced no video frames; "
                    f"check start_seconds ({start}) and end_seconds ({effective_end})"
                )
            raise RuntimeError(f"ffmpeg trim failed: {detail}")
        frame_count, out_duration = _verify_output(temporary)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)

    print(
        f"[ITER 1/1] trimmed video ready ({frame_count} frames, {out_duration:.3f}s) -> {target}",
        flush=True,
    )
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Trim a video to [start_seconds, end_seconds) relative to input start."
    )
    parser.add_argument(
        "--input",
        required=True,
        help="Input video-source directory or video file path.",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Output directory; writes output.mp4 inside.",
    )
    parser.add_argument(
        "--start-seconds",
        default="0",
        help="Inclusive start time in seconds relative to input start (>= 0).",
    )
    parser.add_argument(
        "--end-seconds",
        default="",
        help="Exclusive end time in seconds relative to input start (0 or empty = video end).",
    )
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)

    try:
        trim_video(
            input_path=Path(args.input),
            output_dir=Path(args.output),
            start_seconds=args.start_seconds,
            end_seconds=args.end_seconds,
        )
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"video-trim error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
