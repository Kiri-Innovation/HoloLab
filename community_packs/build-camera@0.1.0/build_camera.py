"""Build one timeless COLMAP PINHOLE camera."""

import json
import math
import sys
from pathlib import Path


def number(value, field):
    try:
        if type(value) in (int, float) and math.isfinite(value):
            return float(value)
    except OverflowError:
        pass
    raise ValueError(f"{field} must be finite")


def vector(value, field, length):
    if not isinstance(value, list) or len(value) != length:
        raise ValueError(f"{field} must contain {length} numbers")
    return [number(item, field) for item in value]


def build_camera(width, height, fx, fy, center_world, qvec_wxyz, cx=None, cy=None):
    for name, size in (("width", width), ("height", height)):
        if type(size) is not int or not 0 < size < 2**64:
            raise ValueError(f"{name} must be a positive integer in pixels")
    fx, fy = number(fx, "fx"), number(fy, "fy")
    if min(fx, fy) <= 0:
        raise ValueError("fx and fy must be positive")
    cx = width / 2 if cx is None else number(cx, "cx")
    cy = height / 2 if cy is None else number(cy, "cy")
    center = vector(center_world, "center_world", 3)
    quaternion = vector(qvec_wxyz, "qvec_wxyz", 4)
    scale = max(map(abs, quaternion))
    if scale == 0:
        raise ValueError("qvec_wxyz must be nonzero")
    quaternion = [value / scale for value in quaternion]
    length = math.hypot(*quaternion)
    w, x, y, z = (value / length for value in quaternion)
    rotation = (
        (1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)),
        (2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)),
        (2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)),
    )
    try:
        translation = [
            -math.fsum(r * c for r, c in zip(row, center, strict=True)) for row in rotation
        ]
    except (OverflowError, ValueError):
        raise ValueError("camera translation exceeds finite precision") from None
    if not all(map(math.isfinite, translation)):
        raise ValueError("camera translation exceeds finite precision")
    return dict(
        model="PINHOLE",
        width=width,
        height=height,
        params=[fx, fy, cx, cy],
        qvec=[w, x, y, z],
        tvec=translation,
    )


def main():
    try:
        config = json.load(sys.stdin)
        camera = build_camera(**config["params"])
        path = Path(config["outputs"]["camera"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(camera, allow_nan=False) + "\n", encoding="utf-8")
    except (ValueError, OSError) as exc:
        raise SystemExit(f"build-camera: {exc}") from exc


if __name__ == "__main__":
    main()
