"""Attach a timed component to its explicitly ordered image array."""

import json
import os
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from colmap4d import colmap_io, sidecar
from PIL import Image


def read_object(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"{path}: duplicate JSON key {key!r}")
            result[key] = value
        return result

    value = json.loads(path.read_text(), object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return value


def ordered_ids(meta, times):
    members = meta.get("rig_members")
    if not isinstance(members, list) or not members:
        raise ValueError("Missing original order: expected rig_members position and image_id")
    positions = {}
    for member in members:
        if not isinstance(member, dict):
            raise ValueError("Invalid rig_members entry")
        position, image_id = member.get("position"), member.get("image_id")
        if type(position) is not int or type(image_id) is not int or position in positions:
            raise ValueError("Invalid or duplicate rig_members position or image_id")
        positions[position] = image_id
    if set(positions) != set(range(len(times))) or set(positions.values()) != set(times):
        raise ValueError(
            "rig_members must cover every timestamp IMAGE_ID at a unique consecutive position"
        )
    return [positions[index] for index in range(len(times))]


def run(config):
    inputs = config["inputs"]
    timestamps = Path(inputs["timestamps"])
    output = Path(config["outputs"]["timed_images"])
    if output.is_symlink() or (output.exists() and (not output.is_dir() or any(output.iterdir()))):
        raise ValueError("Output must be an empty directory or absent")

    time_path = timestamps / "times.bin"
    times = sidecar.read_times_bin(time_path, strict=True)
    if time_path.stat().st_size != 8 + 12 * len(times):
        raise ValueError("Invalid times.bin length")
    meta_path = timestamps / "time_meta.json"
    meta = read_object(meta_path)
    clock = meta.get("clock_domain")
    if (
        (meta.get("time_unit"), meta.get("time_convention")) != ("ns", "mid_exposure")
        or not isinstance(clock, str)
        or not clock.strip()
    ):
        raise ValueError("Expected ns mid_exposure timestamps and a nonempty clock_domain")
    ids = ordered_ids(meta, times)
    old_names = timestamps / "image_names.json"
    if old_names.exists():
        names = read_object(old_names)
        if set(names) != {str(i) for i in ids}:
            raise ValueError("image_names and timestamps must cover the same IMAGE_IDs")
    model_path = timestamps / "images.bin"
    records = colmap_io.read_images_bin(model_path) if model_path.exists() else None
    if records is not None and set(records) != set(times):
        raise ValueError("images.bin and timestamps must cover the same IMAGE_IDs")
    if records is not None and old_names.exists():
        if any(records[i].name != names[str(i)] for i in ids):
            raise ValueError("images.bin and image_names filenames disagree")

    # Match the framework's visible, basename-byte order within this shard.
    sources = sorted(
        (path for path in Path(inputs["images"]).iterdir() if not path.name.startswith(".")),
        key=lambda path: os.fsencode(path.name),
    )
    if len(sources) != len(ids):
        raise ValueError("Image array length must exactly match the declared timestamp positions")

    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent, prefix=".attach-timestamps-") as scratch:
        bundle = Path(scratch) / "bundle"
        pixels = bundle / "images"
        pixels.mkdir(parents=True)
        mapping = {}
        for image_id, source in zip(ids, sources, strict=True):
            if not source.is_file() or "\\" in source.name:
                raise ValueError(f"Expected a flat array of image files: {source}")
            with Image.open(source) as image:
                image.verify()
            shutil.copyfile(source, pixels / source.name)
            mapping[str(image_id)] = source.name
        (bundle / "image_names.json").write_text(json.dumps(mapping))
        for path in (time_path, meta_path, timestamps / "cameras.bin"):
            if path.is_file():
                shutil.copyfile(path, bundle / path.name)
        if records is not None:
            colmap_io.write_images_bin(
                bundle / "images.bin",
                {i: replace(records[i], name=mapping[str(i)]) for i in ids},
            )
        bundle.rename(output)
    return len(sources)


if __name__ == "__main__":
    print(run(json.load(sys.stdin)))
