"""Filesystem paths — user data, package resources, workspace.

The one rule: **user data never lives inside the installed package**. This
keeps the "upgrade = replace binary artifact" model safe.
"""

from __future__ import annotations

import os
import posixpath
import sys
from pathlib import Path

_FORBIDDEN_EXACT_ARTIFACT_ROOTS = frozenset(
    {
        "/",
        "/bin",
        "/boot",
        "/dev",
        "/etc",
        "/lib",
        "/lib64",
        "/proc",
        "/root",
        "/run",
        "/sbin",
        "/sys",
        "/usr",
        "/var",
    }
)
_FORBIDDEN_PREFIX_ARTIFACT_ROOTS = (
    "/bin/",
    "/boot/",
    "/dev/",
    "/etc/",
    "/lib/",
    "/lib64/",
    "/proc/",
    "/sbin/",
    "/sys/",
    "/usr/",
)


def validate_artifact_root_path(raw: str) -> str:
    """Validate and normalize a per-workflow artifact storage root path."""
    if not isinstance(raw, str):
        raise ValueError("artifact_root must be a string")
    trimmed = raw.strip()
    if not trimmed:
        raise ValueError("artifact_root must be a non-empty absolute path")
    if "\0" in trimmed or "\n" in trimmed or "\r" in trimmed:
        raise ValueError("artifact_root contains illegal control characters")
    if not trimmed.startswith("/"):
        raise ValueError(f"artifact_root must be an absolute path, got {raw!r}")
    if ".." in Path(trimmed).parts:
        raise ValueError(f"artifact_root must not contain '..' segments, got {raw!r}")
    normalized = posixpath.normpath(trimmed)
    if normalized in _FORBIDDEN_EXACT_ARTIFACT_ROOTS or any(
        normalized.startswith(prefix) for prefix in _FORBIDDEN_PREFIX_ARTIFACT_ROOTS
    ):
        raise ValueError(f"artifact_root {normalized!r} points to a protected system directory")
    return normalized


def artifact_roots_overlap(a: str, b: str) -> bool:
    """True iff normalized absolute paths ``a`` and ``b`` strictly nest inside one another."""
    na = posixpath.normpath(a)
    nb = posixpath.normpath(b)
    if na == nb:
        return False
    return na.startswith(nb.rstrip("/") + "/") or nb.startswith(na.rstrip("/") + "/")


def user_data_dir() -> Path:
    """Root directory for all HoloLab user data on this machine.

    Precedence: ``$HOLOLAB_HOME`` > ``$XDG_DATA_HOME/hololab`` > ``~/.hololab``.
    On Windows: ``%APPDATA%/hololab``.
    """

    override = os.environ.get("HOLOLAB_HOME")
    if override:
        return Path(override).expanduser().resolve()

    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "hololab"

    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg) / "hololab"

    return Path.home() / ".hololab"


def gateway_data_dir() -> Path:
    """Where the gateway keeps its SQLite and static caches."""

    p = user_data_dir() / "gateway"
    p.mkdir(parents=True, exist_ok=True)
    return p


def node_data_dir() -> Path:
    """Where the node keeps its config, workspace, and pack scans."""

    p = user_data_dir() / "node"
    p.mkdir(parents=True, exist_ok=True)
    return p


def gateway_sqlite_path() -> Path:
    return gateway_data_dir() / "hololab.sqlite"


def default_cache_root() -> Path:
    """Default root of the node's shared weight caches (torch.hub, Hugging Face).

    Node-owned data, so it lives beside the node's other data; follows
    ``node_data_dir()``. The library subdirectories are created by the node.
    """

    return node_data_dir() / "weights"


def default_workspace_root() -> Path:
    """Default location of job artifacts on this node."""

    return node_data_dir() / "artifacts"


def default_installed_packs_dir() -> Path:
    """Default location of community packages installed on this node."""

    return node_data_dir() / "installed_packs"


# Former defaults. Nodes that never configured these paths keep finding what
# they wrote there (see NodeConfig.effective_legacy_workspace_roots and
# NodeConfig.pack_scan_dirs); nothing is moved automatically.
def former_default_workspace_root() -> Path:
    return node_data_dir() / "workspace"


def former_default_installed_packs_dir() -> Path:
    return node_data_dir() / "packs"


def frontend_dist_dir() -> Path | None:
    """Resolve the built frontend directory shipped with the package.

    Returns ``None`` if the frontend has not been built (dev mode without
    ``npm run build``). The gateway serves a placeholder page in that case.
    """

    pkg_root = Path(__file__).resolve().parent
    candidate = pkg_root / "frontend" / "dist"
    if (candidate / "index.html").exists():
        return candidate
    return None
