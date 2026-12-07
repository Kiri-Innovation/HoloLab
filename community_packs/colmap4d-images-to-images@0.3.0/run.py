"""Export one timed component as a HoloLab positional image array."""

import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from array_positions import encode_position
from PIL import Image
from timed import empty_target, jpeg_size, materialize, timed_images


def run(config):
    params = config["params"]
    axis = params.get("axis_labels", ["frame"])
    if (
        not isinstance(axis, list)
        or len(axis) != 1
        or not isinstance(axis[0], str)
        or not axis[0].strip()
        or axis[0] != axis[0].strip()
    ):
        raise ValueError("axis_labels must contain exactly one nonempty axis name")
    order = params.get("order", "time")
    if order not in ("time", "image_id"):
        raise ValueError("order must be time or image_id")
    source = Path(config["inputs"]["timed_images"])
    out = Path(config["outputs"]["images"])
    if out.resolve().is_relative_to(source.resolve()):
        raise ValueError("output cannot be inside the source component")
    empty_target(out)
    times, _, paths = timed_images(source, exact=order == "image_id", allow_model=True)
    ids = sorted(times, key=lambda i: (times[i], i)) if order == "time" else sorted(times)
    with TemporaryDirectory(dir=out.parent, prefix=".timed-images-") as scratch:
        staged = Path(scratch) / "images"
        staged.mkdir()
        for n, i in enumerate(ids):
            stem = encode_position(n)
            if order == "image_id":
                jpeg_size(paths[i])
                materialize(paths[i], staged / f"{stem}.jpg")
            else:
                with Image.open(paths[i]) as image:
                    image.convert("RGB").save(staged / f"{stem}.png")
        staged.rename(out)
    return len(ids)


if __name__ == "__main__":
    try:
        print(run(json.load(sys.stdin)))
    except (OSError, ValueError) as e:
        sys.exit(f"colmap4d-images-to-images: {e}")
