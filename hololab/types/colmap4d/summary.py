"""Summarize a colmap4d model from COLMAP count headers and rig_groups.json.

Only the unsigned little-endian 8-byte headers of cameras.bin, images.bin,
and points3D.bin are read. Record bodies and points_t.bin are not scanned.
"""

from __future__ import annotations

import json
from pathlib import Path

KIND = "colmap4d"


def _sparse_model_dir(root: Path) -> Path | None:
    sparse = root / "sparse"
    preferred = sparse / "0"
    if preferred.is_dir():
        return preferred
    if not sparse.is_dir():
        return None
    children = sorted(child for child in sparse.iterdir() if child.is_dir() and not child.name.startswith("."))
    return children[0] if children else None


def _count_header(path: Path) -> int | None:
    try:
        with path.open("rb", buffering=0) as stream:
            header = stream.read(8)
    except OSError:
        return None
    if len(header) != 8:
        return None
    return int.from_bytes(header, "little")


def _group_count(root: Path, model_dir: Path | None) -> int | None:
    candidates = [root / "rig_groups.json"]
    if model_dir is not None:
        candidates.append(model_dir / "rig_groups.json")
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            payload = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        if isinstance(payload, (list, dict)):
            return len(payload)
        return None
    return None


def summary(path, storage):
    if storage != "dir":
        return None
    root = Path(path)
    model_dir = _sparse_model_dir(root)
    fields: dict[str, int] = {}
    if model_dir is not None:
        cameras = _count_header(model_dir / "cameras.bin")
        images = _count_header(model_dir / "images.bin")
        points = _count_header(model_dir / "points3D.bin")
        if cameras is not None:
            fields["camera_count"] = cameras
        if images is not None:
            fields["image_count"] = images
        if points is not None:
            fields["point_count"] = points
    groups = _group_count(root, model_dir)
    if groups is not None:
        fields["group_count"] = groups
    return {"kind": KIND, "fields": fields}
