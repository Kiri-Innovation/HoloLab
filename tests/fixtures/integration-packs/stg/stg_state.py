#!/usr/bin/env python3
"""State-contract runner for the split HoloLab STG packs.

This is deliberately a narrow adapter: it owns durable artifact layouts while
``train.py`` remains the actual GPU trainer.
"""
from __future__ import annotations

import argparse
import inspect
import json
import os
import re
import selectors
import shutil
import subprocess
import sys
import time
from pathlib import Path


from training.loss.alpha import nonnegative_finite
from training.initialization import initial_scale_ratio
from thirdparty.gaussian_splatting.utils.image_loading import image_load_workers, image_load_queue_size

ROOT = Path(__file__).resolve().parent
SCHEMA = 1

DEFAULTS = {
    "resolution": 2, "duration": 49, "batch": 2, "save_cam": 5,
    "data_device": "cpu", "start_time": 0, "loader": "technicolor",
    "model": "ours_lite", "rdpip": "train_ours_lite", "rgbfunction": "sandwich",
    "densify": 3, "percent_dense": 0.05, "desicnt": 16,
    "densify_until_iter": 5000, "opacity_reset_interval": 1700,
    "densification_interval": 80, "densify_grad_threshold": 0.00008,
    "lambda_dssim": 0.3, "preprocesspoints": 0, "prune_z_min": 1.0,
    "raystart": 0.7, "scaling_lr": 0.0015, "opthr": 0.003,
    "motion_mask_mode": "depth_p10p90", "len_memory_window_train": 100,
    "init_scale_max_ratio": 0.0,
    "preview_pointcloud_alpha": 0.0, "preview_pointcloud_radius": 1, "preview_pointcloud_seed": 0,
}


TRAIN_STRATEGY_KEYS = frozenset({
    "densify_until_iter", "densify_grad_threshold", "densify",
    "densification_interval", "desicnt", "percent_dense", "opthr",
    "prune_z_min", "opacity_reset_interval", "lambda_dssim", "raystart",
})


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _apply_overrides(config: dict, pairs: list[str], *, allowed_keys: frozenset[str] | None = None) -> dict:
    """Apply typed overrides to loaded keys; input structure remains immutable."""
    for pair in pairs:
        if "=" not in pair:
            raise ValueError(f"--set expects KEY=VALUE, got {pair!r}")
        key, _, raw = pair.partition("=")
        key = key.strip()
        if key not in config:
            raise ValueError(f"--set: unknown config key {key!r}")
        if key in {"loader", "time_mode", "train_all", "start_time"}:
            raise ValueError(f"--set: structural config key {key!r} cannot be overridden")
        if allowed_keys is not None and key not in allowed_keys:
            raise ValueError(
                f"--set: config key {key!r} cannot be overridden during train; "
                "only strategy keys are allowed: " + ", ".join(sorted(allowed_keys))
            )
        spec = config[key]
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            value = raw
        if isinstance(spec, bool) and not isinstance(value, bool):
            raise ValueError(f"--set {key}: expected a bool")
        if type(spec) is int and type(value) is not int:
            raise ValueError(f"--set {key}: expected an int")
        if isinstance(spec, float) and type(value) not in (int, float):
            raise ValueError(f"--set {key}: expected a number")
        if isinstance(spec, str) and not isinstance(value, str):
            raise ValueError(f"--set {key}: expected a string")
        config[key] = float(value) if isinstance(spec, float) else value
        if key == "init_scale_max_ratio":
            config[key] = initial_scale_ratio(config[key])
        if key == "preview_pointcloud_alpha" and not 0 <= config[key] <= 1:
            raise ValueError("preview_pointcloud_alpha must be in [0,1]")
        if key == "preview_pointcloud_radius" and not 0 <= config[key] <= 4:
            raise ValueError("preview_pointcloud_radius must be in [0,4]")
        if key == "preview_pointcloud_seed" and config[key] < 0:
            raise ValueError("preview_pointcloud_seed must be nonnegative")
    return config


def _write(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _clone_checkpoint(source: Path, target: Path) -> None:
    """Independent copy-on-write clone where supported; never a mutable hardlink."""
    import fcntl
    temporary = target.with_name(target.name + ".tmp")
    try:
        with source.open("rb") as src, temporary.open("wb") as dst:
            fcntl.ioctl(dst.fileno(), 0x40049409, src.fileno())  # FICLONE
    except OSError:
        temporary.unlink(missing_ok=True)
        shutil.copy2(source, temporary)
    os.replace(temporary, target)


def _write_preview_index(previews: Path) -> None:
    """Index viewer-private comparisons without promoting them to a graph port."""
    frames: list[dict[str, object]] = []
    for image in sorted(previews.glob("iter_*.png")):
        stem = image.stem.removeprefix("iter_")
        if stem.isdigit():
            frames.append({"iteration": int(stem), "path": image.name})
    _write(previews / "index.json", {"schema_version": 1, "frames": frames})


def _link_image(source: str | Path, target: str | Path) -> str:
    """Link directly to retained input bytes, never to intermediate scratch."""
    Path(target).symlink_to(Path(source).resolve(strict=True))
    return str(target)


def _copy_colmap_with_linked_images(source: Path, target: Path) -> None:
    """Keep metadata independent while sharing read-only input image bytes."""
    target.mkdir(parents=True, exist_ok=False)
    for entry in source.iterdir():
        destination = target / entry.name
        if entry.is_dir():
            shutil.copytree(entry, destination, symlinks=False,
                            copy_function=_link_image if entry.name == "images" else shutil.copy2)
        else:
            shutil.copy2(entry, destination)


def _image_link_provenance(root: Path) -> dict:
    # Per-file resolved targets also cover mixed sources and nested symlinks.
    return {
        "image_storage": "symlink",
        "image_source_files": {
            str(path.relative_to(root)): str(path.resolve(strict=True))
            for path in sorted(root.rglob("*"))
            if path.is_symlink() and path.is_file()
        },
        "source_retention": "Input owner must retain image source files unchanged until all dependent supervision artifacts are retired.",
    }


def _materialize_frames(source: Path, target: Path) -> list[str]:
    target.mkdir(parents=True, exist_ok=True)
    entries = [p for p in sorted(source.iterdir()) if not p.name.startswith(".") and p.is_dir()]
    if not entries:
        raise RuntimeError("no arrayed<colmap-folder> elements found")
    ids: list[str] = []
    for index, entry in enumerate(entries):
        if not (entry / "sparse" / "0").is_dir() or not (entry / "images").is_dir():
            raise RuntimeError("invalid colmap-folder element: {}".format(entry))
        frame_id = "{:06d}".format(index)
        _copy_colmap_with_linked_images(entry, target / frame_id)
        ids.append(frame_id)
    return ids


def _load_colmap4d():
    """Import the public colmap4d API, including a source-tree fallback."""
    try:
        import colmap4d
        from colmap4d.validate import exit_code
    except ImportError as exc:
        local_src = ROOT.parent / "packages" / "colmap4d" / "src"
        if local_src.is_dir():
            sys.path.insert(0, str(local_src))
            import colmap4d
            from colmap4d.validate import exit_code
        else:
            raise RuntimeError("stg-init requires colmap4d>=1.0.2") from exc
    return colmap4d, exit_code


def _load_model_view(colmap4d, model_dir: Path):
    """Read poses, point positions and times; skip 2D observations and tracks
    when the installed colmap4d (>=1.0.3) supports it."""
    if "include_tracks" in inspect.signature(colmap4d.load_model_view).parameters:
        return colmap4d.load_model_view(model_dir, include_observations=False, include_tracks=False)
    return colmap4d.load_model_view(model_dir)


def _checked_colmap4d(model_dir: Path, view=None, problems: list | None = None) -> dict:
    """Strictly validate one colmap4d model and summarize what init records.

    ``view``/``problems`` come from an in-process conversion so the model is
    not parsed or validated again; the view is released on return.
    """
    colmap4d, exit_code = _load_colmap4d()
    from colmap4d.validate import validate

    if view is None:
        view = _load_model_view(colmap4d, model_dir)
    if problems is None:
        problems = validate(model_dir, image_ids=view.image_ids(), point_ids=view.point_ids())
    if exit_code(problems, strict=True):
        raise RuntimeError("invalid colmap4d input:\n" + "\n".join(map(str, problems)))
    times = view.effective_times()
    if set(times) != view.image_ids():
        raise RuntimeError("stg-init requires complete colmap4d image times")
    if set(view.effective_points_t()) != view.point_ids():
        raise RuntimeError("stg-init requires complete colmap4d points_t")
    return {
        "images": len(view.image_ids()),
        "points": len(view.point_ids()),
        "t_min_ns": min(times.values()),
        "t_max_ns": max(times.values()),
        "time_meta": view.sidecars.time_meta,
    }


def _selected_temporal_input(colmap4d_path: str | None, colmap_frames: str | None) -> tuple[str, Path]:
    """Return the exactly-one temporal input or raise a user-facing error."""
    connected = [
        ("colmap4d", colmap4d_path),
        ("colmap_frames", colmap_frames),
    ]
    selected = [(kind, value) for kind, value in connected if value]
    if len(selected) != 1:
        present = [kind for kind, value in connected if value]
        if present:
            raise RuntimeError(
                "stg-init requires exactly one of colmap4d or colmap_frames; "
                "both inputs are connected"
            )
        raise RuntimeError(
            "stg-init requires exactly one of colmap4d or colmap_frames; "
            "neither input is connected"
        )
    kind, value = selected[0]
    return kind, Path(value).resolve()


def _classify_temporal_input(path: Path) -> str:
    """Classify the single union input from its unambiguous on-disk shape."""
    if not path.is_dir():
        raise RuntimeError("colmap_4d input must be a directory: {}".format(path))
    if (path / "sparse" / "0").is_dir() and (path / "images").is_dir():
        return "colmap4d"
    entries = [p for p in sorted(path.iterdir()) if not p.name.startswith(".")]
    if entries and all(
        p.is_dir() and (p / "sparse" / "0").is_dir() and (p / "images").is_dir()
        for p in entries
    ):
        return "colmap_frames"
    raise RuntimeError(
        "colmap_4d matches neither colmap4d nor arrayed[frame]<colmap-folder>: {}".format(path)
    )


def _convert_frames_to_colmap4d(source: Path, output: Path) -> dict:
    """Convert ordered colmap-folder elements into one synthetic-time colmap4d."""
    return _convert_frames_to_colmap4d_view(source, output)[0]


def _convert_frames_to_colmap4d_view(source: Path, output: Path) -> tuple[dict, object, list]:
    """Convert, returning ``(assembly, view, problems)`` so init can reuse the
    in-memory model instead of parsing what was just written."""
    colmap4d, exit_code = _load_colmap4d()
    from collections import defaultdict
    from colmap4d import colmap_io
    from colmap4d.validate import validate

    entries = [p for p in sorted(source.iterdir()) if not p.name.startswith(".") and p.is_dir()]
    if not entries:
        raise RuntimeError("no arrayed<colmap-folder> elements found")
    model_dirs = []
    for entry in entries:
        model_dir = entry / "sparse" / "0"
        if not model_dir.is_dir() or not (entry / "images").is_dir():
            raise RuntimeError("invalid colmap-folder element: {}".format(entry))
        model_dirs.append(model_dir)

    cameras = {}
    images = {}
    points = {}
    times = {}
    points_t = {}
    name_to_camera_ids = defaultdict(set)
    camera_id_to_names = defaultdict(set)
    next_camera_id = next_image_id = next_point_id = 1
    linked = 0
    frame_interval_ns = 33_333_333
    for frame_index, (entry, model_dir) in enumerate(zip(entries, model_dirs)):
        base = colmap4d.read_base_model(model_dir)
        camera_map = {
            old_id: next_camera_id + offset
            for offset, old_id in enumerate(sorted(base.cameras))
        }
        next_camera_id += len(camera_map)
        image_map = {
            old_id: next_image_id + offset
            for offset, old_id in enumerate(sorted(base.images))
        }
        next_image_id += len(image_map)
        point_map = {
            old_id: next_point_id + offset
            for offset, old_id in enumerate(sorted(base.points3D))
        }
        next_point_id += len(point_map)
        t_ns = frame_index * frame_interval_ns

        for old_id, camera in base.cameras.items():
            new_id = camera_map[old_id]
            cameras[new_id] = colmap_io.Camera(
                new_id, camera.model, camera.width, camera.height, list(camera.params)
            )

        for old_id, image in base.images.items():
            new_id = image_map[old_id]
            new_camera_id = camera_map[image.camera_id]
            new_name = "frame_{:04d}/{}".format(frame_index, image.name)
            images[new_id] = colmap_io.Image(
                new_id,
                new_name,
                new_camera_id,
                list(image.qvec),
                list(image.tvec),
                list(image.xys),
                [
                    point_map.get(point_id, colmap_io.INVALID_POINT3D_ID)
                    for point_id in image.point3D_ids
                ],
            )
            times[new_id] = t_ns
            device = Path(image.name).stem
            name_to_camera_ids[device].add(new_camera_id)
            camera_id_to_names[new_camera_id].add(device)
            source_image = entry / "images" / image.name
            if not source_image.is_file():
                raise RuntimeError("colmap-frame image does not exist: {}".format(source_image))
            target = output / "images" / new_name
            target.parent.mkdir(parents=True, exist_ok=True)
            _link_image(source_image, target)
            linked += 1

        for old_id, point in base.points3D.items():
            new_id = point_map[old_id]
            track = [
                (image_map[image_id], point2d_idx)
                for image_id, point2d_idx in point.track
                if image_id in image_map
            ]
            points[new_id] = colmap_io.Point3D(
                new_id,
                list(point.xyz),
                list(point.rgb),
                point.error,
                track,
            )
            points_t[new_id] = t_ns

    devices = {}
    for device in sorted(name_to_camera_ids):
        exclusive = sorted(
            camera_id
            for camera_id in name_to_camera_ids[device]
            if len(camera_id_to_names[camera_id]) == 1
        )
        devices[device] = {"camera_ids": exclusive} if exclusive else {}

    sparse = output / "sparse" / "0"
    sparse.mkdir(parents=True, exist_ok=True)
    colmap_io.write_cameras_bin(sparse / "cameras.bin", cameras)
    colmap_io.write_images_bin(sparse / "images.bin", images)
    colmap_io.write_points3D_bin(sparse / "points3D.bin", points)
    colmap4d.write_times_bin(sparse / "times.bin", times)
    colmap4d.write_points_t_bin(sparse / "points_t.bin", points_t)
    colmap4d.write_time_meta(
        sparse / "time_meta.json",
        {
            "colmap4d_spec": "1.0",
            "time_convention": "mid_exposure",
            "time_unit": "ns",
            "clock_domain": "synthetic_uniform",
            "devices": devices,
            "conversion": {
                "source": "hololab.k4d/stg-init",
                "source_kind": "arrayed_colmap_folder",
                "num_frames": len(entries),
                "frame_interval_ns": frame_interval_ns,
                "timestamps": "synthetic (frame_index * frame_interval_ns)",
                "point_time_policy": "frame instant",
            },
        },
    )

    # The id sets are exactly what was just written; do not re-read the model.
    problems = validate(sparse, image_ids=set(images), point_ids=set(points))
    if exit_code(problems, strict=True):
        raise RuntimeError(
            "converted colmap_frames failed strict colmap4d validation:\n"
            + "\n".join(map(str, problems))
        )
    hololab = output / ".hololab"
    hololab.mkdir(parents=True, exist_ok=True)
    assembly = {
        "format": "hololab.stg-unified-colmap4d",
        "format_version": 1,
        "source_kind": "colmap_frames",
        "source_groups": len(entries),
        "images": len(images),
        "points": len(points),
        "cameras": len(cameras),
        "materialized_images": linked,  # Compatibility: number of available image paths.
        **_image_link_provenance(output),
        "clock_domain": "synthetic_uniform",
        "normalization": "j / max(N - 1, 1)",
        "validation_problems": [str(problem) for problem in problems],
    }
    _write(hololab / "assembly.json", assembly)
    view = colmap4d.ModelView(
        colmap_io.BaseModel(cameras, images, points),
        colmap4d.Sidecars(times, points_t, colmap4d.read_time_meta(sparse / "time_meta.json")),
    )
    return assembly, view, problems


def _make_source(supervision: Path, scratch: Path, start_time: int) -> Path:
    manifest = _json(supervision / "manifest.json")
    if manifest.get("source_kind") == "colmap_shards":
        from stg_shards import read_manifest
        read_manifest(supervision / "colmap4d")
        return supervision / "colmap4d"
    if manifest.get("source_kind") == "colmap4d":
        source = supervision / "colmap4d"
        if not (source / "sparse" / "0" / "times.bin").is_file() and not (
            source / "sparse" / "0" / "times.txt"
        ).is_file():
            raise RuntimeError("colmap4d supervision lacks per-image times")
        return source
    frames = manifest["frames"]
    if start_time >= len(frames):
        raise RuntimeError("start_time {} outside {} supervision frames".format(start_time, len(frames)))
    container = scratch / "colmap_container"
    for index, frame_id in enumerate(frames):
        slot = container / "colmap_{}".format(index)
        slot.mkdir(parents=True, exist_ok=True)
        # Scratch links point into supervision; supervision image links resolve
        # directly to retained inputs, while sparse metadata has its own bytes.
        (slot / "sparse").symlink_to((supervision / "frames" / frame_id / "sparse").resolve(), target_is_directory=True)
        (slot / "images").symlink_to((supervision / "frames" / frame_id / "images").resolve(), target_is_directory=True)
    return container / "colmap_{}".format(start_time)


def _command(config: dict, source: Path, model_path: Path, total: int, *, checkpoint: Path | None = None, init_only: bool = False, preview_every: int = 100) -> list[str]:
    cmd = [sys.executable, str(ROOT / "train.py"), "--quiet", "--eval",
           "--source_path", str(source), "--model_path", str(model_path),
           "--iterations", str(total), "--save_iterations", str(total),
           "--checkpoint_iterations", str(total),
           "--temporal-bridge-at-iter", "", "--difix-replace-at-iter", "",
           "--preview-every", str(preview_every)]
    if init_only:
        # Init renders a single step-0 preview, so never decode every GT image
        # up front; restore the unconditional lazy loading init had until 0.3.2.
        cmd.extend(["--init-only", "--lazy-load-images"])
    if checkpoint is not None:
        cmd.extend(["--start_checkpoint", str(checkpoint)])
    flags = {
        "motion_mask_mode": "--motion-mask-mode", "len_memory_window_train": "--len-memory-window-train",
        "prune_z_min": "--prune_z_min", "raystart": "--raystart",
        "lazy_load_images": "--lazy-load-images", "gtisint8": "--gtisint8",
        "image_load_workers": "--image-load-workers", "image_load_queue_size": "--image-load-queue-size",
    }
    for key, value in config.items():
        if key in {"start_time", "save_cam"} or (init_only and key == "lazy_load_images"):
            continue
        flag = flags.get(key, "--" + key)
        if isinstance(value, bool):
            if value:
                cmd.append(flag)
            continue
        cmd.append(f"{flag}={value}")
    cmd.extend(["--save_cam", str(config["save_cam"])])
    return cmd


_TQDM_PROGRESS = re.compile(r"Training progress:.*?(\d+)/(\d+)")


def _trainer_environment(command: list[str]) -> dict[str, str]:
    environment = dict(os.environ)
    # Set this before the child imports torch. Respect either spelling of an
    # explicit operator configuration (PYTORCH_ALLOC_CONF is the newer alias).
    if not any(key in environment for key in ("PYTORCH_ALLOC_CONF", "PYTORCH_CUDA_ALLOC_CONF")):
        environment["PYTORCH_CUDA_ALLOC_CONF"] = "expandable_segments:True"
    if "--init-only" in command:
        environment.setdefault("OMP_NUM_THREADS", "8")
        environment.setdefault("OPENBLAS_NUM_THREADS", "8")
    return environment


def _run_trainer(command: list[str], *, cwd: Path, start_iteration: int, target_iteration: int) -> None:
    """Forward trainer streams and normalize local tqdm counts to global STG iterations."""
    import shlex
    print("[trainer-command] " + shlex.join(command), flush=True)
    environment = _trainer_environment(command)
    for key in ("PYTORCH_ALLOC_CONF", "PYTORCH_CUDA_ALLOC_CONF"):
        if key in environment:
            print(f"[trainer-env] {key}={environment[key]}", flush=True)
    proc = subprocess.Popen(command, cwd=cwd, env=environment,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None and proc.stderr is not None
    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ, sys.stdout.buffer)
    selector.register(proc.stderr, selectors.EVENT_READ, sys.stderr.buffer)
    stderr_tail = b""
    last_reported: int | None = None
    while selector.get_map():
        for key, _ in selector.select():
            chunk = os.read(key.fileobj.fileno(), 65536)
            if not chunk:
                selector.unregister(key.fileobj)
                continue
            key.data.write(chunk)
            key.data.flush()
            if key.fileobj is not proc.stderr:
                continue
            stderr_tail = (stderr_tail + chunk)[-8192:]
            matches = list(_TQDM_PROGRESS.finditer(stderr_tail.decode("utf-8", errors="ignore")))
            if not matches:
                continue
            local_iteration = int(matches[-1].group(1))
            global_iteration = min(target_iteration, start_iteration + local_iteration)
            if global_iteration != last_reported:
                print(f"[ITER {global_iteration}/{target_iteration}]", flush=True)
                last_reported = global_iteration
    exit_code = proc.wait()
    if exit_code:
        raise subprocess.CalledProcessError(exit_code, command)


def init(ns: argparse.Namespace) -> None:
    config = dict(DEFAULTS)
    config.update(_json(Path(ns.config).resolve()))
    _apply_overrides(config, getattr(ns, "set", []))
    sup = Path(ns.supervision).resolve()
    state = Path(ns.state).resolve()
    ids = _materialize_frames(Path(ns.colmap_frames).resolve(), sup / "frames")
    _write(sup / "manifest.json", {
        "schema_version": SCHEMA, "frames": ids, **_image_link_provenance(sup),
    })
    state.mkdir(parents=True, exist_ok=True)
    scratch = Path(ns.scratch).resolve()
    source = _make_source(sup, scratch, int(config["start_time"]))
    if ns.flow_dir:
        # Flow initialization is intentionally init-only; copy it into the
        # durable supervision artifact so the initialization provenance holds.
        shutil.copytree(Path(ns.flow_dir).resolve(), sup / "flow", symlinks=False)
    cmd = _command(config, source, state, 0, init_only=True)
    if ns.flow_dir:
        cmd.extend(["--use-flow", str(sup / "flow")])
    _run_trainer(cmd, cwd=ROOT, start_iteration=0, target_iteration=0)
    checkpoint = state / "chkpnt0.pth"
    if not checkpoint.is_file():
        raise RuntimeError("init did not write chkpnt0.pth")
    clone_started = time.perf_counter()
    _clone_checkpoint(checkpoint, state / "checkpoint.pth")
    print(f"[timing] checkpoint alias: {time.perf_counter()-clone_started:.3f}s", flush=True)
    comparison = state / "save_cam" / "iter0_ssim.png"
    if not comparison.is_file():
        raise RuntimeError("init did not write save_cam/iter0_ssim.png")
    shutil.copy2(comparison, Path(ns.preview).resolve())
    history = state / "preview_history"
    history.mkdir(parents=True, exist_ok=True)
    shutil.copy2(comparison, history / "iter_000000.png")
    _write(state / "state.json", {"schema_version": SCHEMA, "iteration": 0, "config": config})


def init_colmap4d(ns: argparse.Namespace, checked: dict | None = None) -> None:
    config = dict(DEFAULTS)
    config.update(_json(Path(ns.config).resolve()))
    _apply_overrides(config, getattr(ns, "set", []))
    config["loader"] = "colmap4d"
    config["time_mode"] = "continuous"
    config["train_all"] = bool(getattr(ns, "train_all", True))
    config["start_time"] = 0

    source = Path(ns.colmap4d).resolve()
    model_dir = source / "sparse" / "0" if (source / "sparse" / "0").is_dir() else source
    if checked is None:
        checked = _checked_colmap4d(model_dir)

    assembly_path = source / ".hololab" / "assembly.json"
    assembly = _json(assembly_path) if assembly_path.is_file() else {}
    if assembly.get("source_groups"):
        # Transitional compatibility for STG internals that still use duration
        # as a render/flow resolution. Camera sampling no longer uses it.
        config["duration"] = int(assembly["source_groups"])

    sup = Path(ns.supervision).resolve()
    sharded = bool(getattr(ns, "sharded", False))
    if sharded:
        config["duration"] = checked["source_groups"]
    else:
        _copy_colmap_with_linked_images(source, sup / "colmap4d")
    flow_dir = getattr(ns, "flow_dir", None)
    if flow_dir:
        shutil.copytree(Path(flow_dir).resolve(), sup / "flow", symlinks=False)
    _write(
        sup / "manifest.json",
        {
            "schema_version": SCHEMA,
            "source_kind": "colmap_shards" if sharded else "colmap4d",
            **({"shard_manifest": "colmap4d/stg_shards.json", "min_stg_train_version": "0.4.17"} if sharded else {}),
            **_image_link_provenance(sup / "colmap4d"),
            "images": checked["images"],
            "points": checked["points"],
            "t_min_ns": checked["t_min_ns"],
            "t_max_ns": checked["t_max_ns"],
            "normalization": "(t_ns - t_min_ns) / max(t_max_ns - t_min_ns, 1)",
            "time_meta": checked["time_meta"],
        },
    )

    state = Path(ns.state).resolve()
    state.mkdir(parents=True, exist_ok=True)
    scratch = Path(ns.scratch).resolve()
    training_source = _make_source(sup, scratch, 0)
    cmd = _command(config, training_source, state, 0, init_only=True)
    if flow_dir:
        cmd.extend(["--use-flow", str(sup / "flow")])
    _run_trainer(cmd, cwd=ROOT, start_iteration=0, target_iteration=0)
    checkpoint = state / "chkpnt0.pth"
    if not checkpoint.is_file():
        raise RuntimeError("init did not write chkpnt0.pth")
    clone_started = time.perf_counter()
    _clone_checkpoint(checkpoint, state / "checkpoint.pth")
    print(f"[timing] checkpoint alias: {time.perf_counter()-clone_started:.3f}s", flush=True)
    comparison = state / "save_cam" / "iter0_ssim.png"
    if not comparison.is_file():
        raise RuntimeError("init did not write save_cam/iter0_ssim.png")
    shutil.copy2(comparison, Path(ns.preview).resolve())
    history = state / "preview_history"
    history.mkdir(parents=True, exist_ok=True)
    shutil.copy2(comparison, history / "iter_000000.png")
    _write(
        state / "state.json",
        {
            "schema_version": SCHEMA,
            "iteration": 0,
            "config": config,
            "input_kind": getattr(ns, "input_kind", "colmap4d"),
            "time_meta": checked["time_meta"],
        },
    )


def init_unified(ns: argparse.Namespace) -> None:
    """Normalize either public input contract to colmap4d, then use one kernel path."""
    input_kind, source = _selected_temporal_input(ns.colmap4d, ns.colmap_frames)
    checked = None
    if input_kind == "colmap_frames":
        from stg_shards import build_shards
        started = time.perf_counter()
        sup = Path(ns.supervision).resolve()
        checked = build_shards(source, sup / "colmap4d")
        ns.sharded = True
        ns.train_all = False
        print(f"[timing] shard manifest: {time.perf_counter()-started:.3f}s", flush=True)
    else:
        ns.train_all = True
    ns.colmap4d = str(source)
    ns.input_kind = input_kind
    init_colmap4d(ns, checked)


def init_union(ns: argparse.Namespace) -> None:
    """Dispatch the single union port by physical shape, then reuse the unified path."""
    source = Path(ns.colmap_4d).resolve()
    input_kind = _classify_temporal_input(source)
    print("[stg-init] colmap_4d detected as {}".format(input_kind), flush=True)
    ns.colmap4d = str(source) if input_kind == "colmap4d" else None
    ns.colmap_frames = str(source) if input_kind == "colmap_frames" else None
    init_unified(ns)


def _continued_state_metadata(metadata: dict, total: int, config: dict) -> dict:
    """Advance a state without dropping temporal-source provenance."""
    result = {"schema_version": SCHEMA, "iteration": total, "config": config}
    for key in ("input_kind", "time_meta"):
        if key in metadata:
            result[key] = metadata[key]
    return result


def train(ns: argparse.Namespace) -> None:
    previous = Path(ns.state).resolve()
    metadata = _json(previous / "state.json")
    if metadata.get("schema_version") != SCHEMA:
        raise RuntimeError("unsupported stg-training-state schema")
    checkpoint = previous / "checkpoint.pth"
    if not checkpoint.is_file():
        raise RuntimeError("state lacks checkpoint.pth")
    total = int(metadata["iteration"]) + int(ns.iterations)
    out = Path(ns.output).resolve()
    out.mkdir(parents=True, exist_ok=True)
    # Diagnostics are private state data.  They travel with a training state
    # for continuation, but deliberately are not a separately-wireable port.
    previews = out / "previews"
    previews.mkdir(parents=True, exist_ok=True)
    # ``preview_history`` is the 0.4.3-and-earlier layout.  Read it as a
    # compatibility fallback, then always write the 0.4.4 state layout.
    prior_history = previous / "previews"
    if not prior_history.is_dir():
        prior_history = previous / "preview_history"
    if prior_history.is_dir():
        shutil.copytree(prior_history, previews, dirs_exist_ok=True)
    config = dict(metadata["config"])
    _apply_overrides(config, getattr(ns, "set", []), allowed_keys=TRAIN_STRATEGY_KEYS)
    config["lambda_sil"] = nonnegative_finite(getattr(ns, "lambda_sil", 0.0))
    config["save_cam"] = int(ns.save_cam)
    config["lazy_load_images"] = bool(getattr(ns, "lazy_load_images", False))
    config["gtisint8"] = int(getattr(ns, "gtisint8", 0))
    config["image_load_workers"] = image_load_workers(getattr(ns, "image_load_workers", 6))
    config["image_load_queue_size"] = image_load_queue_size(getattr(ns, "image_load_queue_size", 6))
    source = _make_source(Path(ns.supervision).resolve(), Path(ns.scratch).resolve(), int(config["start_time"]))
    _run_trainer(_command(config, source, out, total, checkpoint=checkpoint,
                          preview_every=int(ns.preview_every)), cwd=ROOT,
                 start_iteration=int(metadata["iteration"]), target_iteration=total)
    produced = out / "chkpnt{}.pth".format(total)
    if not produced.is_file():
        raise RuntimeError("training did not write {}".format(produced.name))
    _clone_checkpoint(produced, out / "checkpoint.pth")
    save_cam = out / "save_cam"
    previous_iteration = int(metadata["iteration"])
    for image in sorted(save_cam.glob("iter*_ssim.png")):
        iteration = image.name.removeprefix("iter").removesuffix("_ssim.png")
        # train_loop always emits an ``iter0`` setup diagnostic, even when
        # restoring K>0.  History was copied above, so only adopt images
        # from this run's global interval and never relabel that setup image
        # as the genuine iteration-0 comparison.
        if iteration.isdigit() and previous_iteration < int(iteration) <= total:
            shutil.copy2(image, previews / "iter_{:06d}.png".format(int(iteration)))
    _write_preview_index(previews)
    _write(out / "state.json", _continued_state_metadata(metadata, total, config))


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(required=True)
    p = sub.add_parser("init")
    p.add_argument("--colmap-frames", required=True); p.add_argument("--supervision", required=True)
    p.add_argument("--state", required=True); p.add_argument("--scratch", required=True); p.add_argument("--config", required=True); p.add_argument("--preview", required=True)
    p.add_argument("--flow-dir")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help="Override a training config key, e.g. --set resolution=1")
    p.set_defaults(func=init)
    p = sub.add_parser("init-colmap4d")
    p.add_argument("--colmap4d", required=True); p.add_argument("--supervision", required=True)
    p.add_argument("--state", required=True); p.add_argument("--scratch", required=True); p.add_argument("--config", required=True); p.add_argument("--preview", required=True)
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help="Override a training config key, e.g. --set resolution=1")
    p.set_defaults(func=init_colmap4d)
    p = sub.add_parser("init-unified")
    p.add_argument("--colmap4d")
    p.add_argument("--colmap-frames")
    p.add_argument("--supervision", required=True); p.add_argument("--state", required=True)
    p.add_argument("--scratch", required=True); p.add_argument("--config", required=True)
    p.add_argument("--preview", required=True); p.add_argument("--flow-dir")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help="Override a training config key, e.g. --set resolution=1")
    p.set_defaults(func=init_unified)
    p = sub.add_parser("init-union")
    p.add_argument("--colmap-4d", required=True)
    p.add_argument("--supervision", required=True); p.add_argument("--state", required=True)
    p.add_argument("--scratch", required=True); p.add_argument("--config", required=True)
    p.add_argument("--preview", required=True); p.add_argument("--flow-dir")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help="Override a training config key, e.g. --set resolution=1")
    p.set_defaults(func=init_union)
    p = sub.add_parser("train")
    p.add_argument("--state", required=True); p.add_argument("--supervision", required=True)
    p.add_argument("--output", required=True); p.add_argument("--scratch", required=True)
    p.add_argument("--iterations", required=True, type=int); p.add_argument("--save-cam", type=int, default=5); p.add_argument("--preview-every", type=int, default=100)
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help="Override a strategy key for this stage; persisted in the output state")
    p.add_argument("--lambda_sil", type=nonnegative_finite, default=0.0)
    p.add_argument("--lazy-load-images", action="store_true", help="Decode GT on first access (CPU cache is unbounded)")
    p.add_argument("--gtisint8", type=int, choices=(0, 1), default=0, help="GT cache: 0=float, 1=uint8")
    p.add_argument("--image-load-workers", type=image_load_workers, default=6)
    p.add_argument("--image-load-queue-size", type=image_load_queue_size, default=6)
    p.set_defaults(func=train)
    ns = parser.parse_args()
    if getattr(ns, "iterations", 1) < 1:
        parser.error("--iterations must be >= 1")
    if getattr(ns, "preview_every", 100) < 0:
        parser.error("--preview-every must be >= 0")
    started = time.perf_counter()
    ns.func(ns)
    if ns.func in (init, init_union, init_unified, init_colmap4d):
        state = Path(ns.state)
        if (state / "state.json").is_file():
            (state / ".hololab-done").write_text("complete\n")
    print(f"[timing] stg-state total: {time.perf_counter()-started:.3f}s", flush=True)


if __name__ == "__main__":
    main()
