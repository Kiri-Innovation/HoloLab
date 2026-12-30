"""Lightweight summary for a TRiGS checkpoint file (no full tensor load)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import torch


def summary(path: Path, **_kwargs: Any) -> dict[str, Any]:
    path = Path(path)
    if not path.is_file():
        return {"error": f"missing file: {path}"}
    size_mb = path.stat().st_size / (1024 * 1024)
    fields: dict[str, Any] = {
        "file": path.name,
        "size_mb": round(size_mb, 2),
        "kind": "open4dgs-trigs-checkpoint",
    }
    try:
        ckpt = torch.load(path, map_location="cpu", weights_only=False, mmap=True)
    except Exception as exc:  # noqa: BLE001
        fields["load_error"] = str(exc)
        return {"fields": fields}

    params = ckpt.get("params") or ckpt.get("splats")
    if isinstance(params, dict):
        fields["param_keys"] = sorted(params.keys())
        means = params.get("means")
        if hasattr(means, "shape"):
            fields["n_primitives"] = int(means.shape[0])
    fields["top_keys"] = sorted(ckpt.keys()) if isinstance(ckpt, dict) else []
    for key in ("step", "fps", "n_frames", "sh_degree", "format"):
        if isinstance(ckpt, dict) and key in ckpt:
            fields[key] = ckpt[key]
    sidecar = path.with_suffix(path.suffix + ".meta.json")
    if sidecar.is_file():
        try:
            fields["sidecar"] = json.loads(sidecar.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            fields["sidecar"] = "invalid-json"
    fields["viewer_cli"] = (
        f"PYTHONPATH=<open4dgs-trigs/src> python -m trigs.core.viewer "
        f"--ckpt {path} --port 8080"
    )
    return {"fields": fields}