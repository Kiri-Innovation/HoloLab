"""Export one timed component as a HoloLab positional image array."""

import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from array_positions import encode_position
from PIL import Image
from timed import empty_target, materialize, timed_images

# Extensions dispatched by HoloLab's image type, keyed by decoded format.
SOURCE_SUFFIXES = {
    "JPEG": (".jpg", ".jpeg"),
    "PNG": (".png",),
    "GIF": (".gif",),
    "WEBP": (".webp",),
}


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
    output_format = params.get("output_format", "source")
    if output_format not in ("source", "png"):
        raise ValueError("output_format must be source or png")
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
            path = paths[i]
            with Image.open(path) as image:
                if getattr(image, "n_frames", 1) != 1:
                    raise ValueError(f"expected a single-frame image: {path}")
                if output_format == "png":
                    image.convert("RGB").save(staged / f"{stem}.png")
                    continue
                suffixes = SOURCE_SUFFIXES.get(image.format)
                if not suffixes:
                    raise ValueError(f"unsupported source image format {image.format!r}: {path}")
                suffix = path.suffix.lower()
                if suffix not in suffixes:
                    suffix = suffixes[0]
                image.verify()
            materialize(path, staged / f"{stem}{suffix}")
        staged.rename(out)
    return len(ids)


if __name__ == "__main__":
    try:
        print(run(json.load(sys.stdin)))
    except (OSError, ValueError) as e:
        sys.exit(f"colmap4d-images-to-images: {e}")
