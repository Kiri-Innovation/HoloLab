"""Timed image bundle input and lifecycle-safe image materialization."""

import errno
import json
import os
import re
import shutil
import struct
from pathlib import Path

from colmap4d import sidecar
from colmap4d.colmap_io import read_images_bin
from PIL import Image


def read_json(path):
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"{path}: duplicate JSON key {key!r}")
            obj[key] = value
        return obj

    obj = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    if not isinstance(obj, dict):
        raise ValueError(f"{path}: expected an object")
    return obj


def clock_key(meta):
    domain = meta.get("clock_domain")
    if (
        meta.get("colmap4d_spec", "1.0") != "1.0"
        or meta.get("time_unit", "ns") != "ns"
        or meta.get("time_convention") != "mid_exposure"
        or not isinstance(domain, str)
        or not domain.strip()
        or domain != domain.strip()
    ):
        raise ValueError("expected COLMAP4D 1.0 ns mid_exposure on a declared clock_domain")
    return domain


def write_json(path, obj):
    path.write_text(
        json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8"
    )


def timed_images(root, *, exact=True, allow_model=False):
    path = root / "times.bin"
    try:
        times = sidecar.read_times_bin(path, strict=True)
    except struct.error as exc:
        raise ValueError(f"{path}: truncated times.bin") from exc
    if path.stat().st_size != 8 + 12 * len(times):
        raise ValueError(f"{path}: trailing data in times.bin")
    if allow_model and (root / "images.bin").is_file():
        names = {
            i: record.name
            for i, record in read_images_bin(
                root / "images.bin", include_observations=False
            ).items()
        }
    else:
        names = {}
        for key, name in read_json(root / "image_names.json").items():
            if not re.fullmatch(r"0|[1-9][0-9]{0,9}", key) or int(key) >= 2**32:
                raise ValueError(f"{root}: invalid image ID {key!r}")
            names[int(key)] = name
    if not times or not times.keys() <= names.keys() or (exact and times.keys() != names.keys()):
        raise ValueError(f"{root}: image name/time IDs must match and contain images")
    selected = {i: names[i] for i in times}
    paths = {}
    image_root = (root / "images").resolve(strict=True)
    for i, name in selected.items():
        if not isinstance(name, str) or not name or "\\" in name or "\0" in name:
            raise ValueError(f"{root}: unsafe image name {name!r}")
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts or (exact and relative.name != name):
            raise ValueError(f"{root}: unsafe image name {name!r}")
        item = image_root / relative
        real = item.resolve(strict=True)
        if not real.is_file():
            raise ValueError(f"{root}: missing image {name!r}")
        paths[i] = item
    if len(set(selected.values())) != len(times):
        raise ValueError(f"{root}: image filenames must be unique")
    if exact and set(selected.values()) != {p.name for p in image_root.iterdir()}:
        raise ValueError(f"{root}: unlisted files in images/")
    return times, selected, paths


def jpeg_size(source):
    with Image.open(source) as image:
        if image.format != "JPEG":
            raise ValueError(f"expected JPEG: {source}")
        size = image.size
        image.verify()
    return size


def materialize(source, target):
    real = source.resolve(strict=True)
    try:
        os.link(real, target)
    except OSError as exc:
        if exc.errno not in (
            errno.EXDEV,
            errno.EPERM,
            errno.EACCES,
            errno.EOPNOTSUPP,
            errno.EMLINK,
        ):
            raise
        shutil.copyfile(real, target)


def empty_target(path):
    if path.is_symlink() or (path.exists() and (not path.is_dir() or any(path.iterdir()))):
        raise ValueError(f"expected absent or empty output: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
