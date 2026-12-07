"""Adapt a timed image component to the shared positional undistortion core."""

import json
import os
import re
import shutil
import struct
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from array_positions import encode_position
from position_model import read_images
from undistort import main as undistort


def read_object(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"{path}: duplicate key {key!r}")
            result[key] = value
        return result

    data = json.loads(path.read_text(), object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return data


def validate(source, cams):
    names = read_object(source / "image_names.json")
    meta = read_object(source / "time_meta.json")
    domain = meta.get("clock_domain")
    if (
        meta.get("colmap4d_spec", "1.0") != "1.0"
        or meta.get("time_unit", "ns") != "ns"
        or meta.get("time_convention") != "mid_exposure"
        or not isinstance(domain, str)
        or not domain.strip()
        or domain.strip() != domain
    ):
        raise ValueError("expected COLMAP4D v1 ns mid_exposure with a clock_domain")

    raw = (source / "times.bin").read_bytes()
    if len(raw) < 8 or (len(raw) - 8) % 12:
        raise ValueError("invalid times.bin length")
    ids = [str(i) for i, _ in struct.iter_unpack("<Iq", raw[8:])]
    if not ids or struct.unpack_from("<Q", raw)[0] != len(ids) or len(set(ids)) != len(ids):
        raise ValueError("invalid times.bin count or duplicate IMAGE_ID")
    rows = [row for row, _ in read_images(cams / "images.txt")]
    if set(ids) != names.keys() or set(ids) != {row[0] for row in rows}:
        raise ValueError("timestamp, filename and calibration IMAGE_ID sets must match")

    rig = meta.get("rig_members")
    if rig is not None:
        if (
            not isinstance(rig, list)
            or len(rig) != len(rows)
            or any(
                not isinstance(item, dict)
                or type(item.get("position")) is not int
                or type(item.get("image_id")) is not int
                or item["position"] != position
                or str(item["image_id"]) != row[0]
                for position, (item, row) in enumerate(zip(rig, rows, strict=True))
            )
        ):
            raise ValueError("rig_members must match the ascending IMAGE_ID camera slots")
        for key in ("alias", "capId"):
            values = [item.get(key) for item in rig]
            if any(not isinstance(value, str) or not value.strip() for value in values) or len(
                set(values)
            ) != len(rig):
                raise ValueError(f"rig_members must have unique {key} values")

    source_slots = [item.get("original_position", i) for i, item in enumerate(rig or [])]
    if any(type(slot) is not int or slot < 0 for slot in source_slots) or len(
        set(source_slots)
    ) != len(source_slots):
        raise ValueError("rig_members original positions must be unique nonnegative integers")

    ordered = []
    image_root = (source / "images").resolve(strict=True)
    for position, row in enumerate(rows):
        iid, calibration_name = row[0], row[9]
        name = names[iid]
        if (
            not isinstance(name, str)
            or not name
            or name.startswith(".")
            or "/" in name
            or "\\" in name
            or "\0" in name
            or not Path(name).suffix
        ):
            raise ValueError(f"invalid flat image filename for IMAGE_ID={iid}")
        path = image_root / name
        if not path.is_file():
            raise ValueError(f"missing image for IMAGE_ID={iid}: {name}")
        if calibration_name != name:
            match = re.fullmatch(r"f(\d+)__cam(\d+)", path.stem)
            if (
                rig is None
                or Path(calibration_name).stem != encode_position(position)
                or match is None
                or int(match[1]) != source_slots[position] + 1
                or int(match[2]) != source_slots[position]
            ):
                raise ValueError(f"image/calibration name or rig slot mismatch for IMAGE_ID={iid}")
        ordered.append(path)
    if len({path.name for path in ordered}) != len(rows) or {path.name for path in ordered} != {
        path.name for path in image_root.iterdir()
    }:
        raise ValueError("images/ must contain exactly one uniquely named file per IMAGE_ID")
    return ordered


def run(config):
    inputs, outputs, params = (config[key] for key in ("inputs", "outputs", "params"))
    source, cams = Path(inputs["timed_images"]), Path(inputs["cams"])
    ordered = validate(source, cams)
    scratch = Path(config["scratch"])
    scratch.mkdir(parents=True, exist_ok=True)
    target = Path(outputs["timed_images"])
    target.parent.mkdir(parents=True, exist_ok=True)
    marker = Path(outputs["cams"]) / ".hololab-done"
    marker.unlink(missing_ok=True)

    with TemporaryDirectory(dir=scratch, prefix="timed-") as tmp:
        positional = Path(tmp) / "images"
        positional.mkdir()
        staged = []
        for index, path in enumerate(ordered):
            name = encode_position(index) + path.suffix
            (positional / name).symlink_to(path)
            staged.append(name)

        argv = [
            "undistort.py",
            "--cams",
            str(cams),
            "--images",
            str(positional),
            "--cams-out",
            outputs["cams"],
            "--images-out",
            outputs["images"],
            "--scratch",
            config["scratch"],
            "--staging",
            config["staging"],
        ]
        for key in ("blank_pixels", "io_workers", "png_compress", "chunk_size", "dtype"):
            argv.extend(("--" + key.replace("_", "-"), str(params[key])))
        original = sys.argv
        try:
            sys.argv = argv
            status = undistort()
        finally:
            sys.argv = original
        if status:
            return status

    with TemporaryDirectory(dir=target.parent, prefix=".timed-output-") as tmp:
        bundle = Path(tmp) / "bundle"
        (bundle / "images").mkdir(parents=True)
        for name, path in zip(staged, ordered, strict=True):
            rendered = Path(outputs["images"]) / name
            dest = bundle / "images" / path.name
            try:
                os.link(rendered, dest)
            except OSError:
                shutil.copyfile(rendered, dest)
        for name in ("image_names.json", "times.bin", "time_meta.json"):
            shutil.copyfile(source / name, bundle / name)
        # The runner may precreate the directory or retry an incomplete shard.
        if target.exists():
            shutil.rmtree(target)
        bundle.rename(target)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(run(json.load(sys.stdin)))
    except (OSError, ValueError) as exc:
        sys.exit(f"image-undistort-colmap4d: {exc}")
