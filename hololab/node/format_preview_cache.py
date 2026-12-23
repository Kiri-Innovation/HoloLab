"""Persistent, bounded cache of format-library scan results (never source files)."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from types import ModuleType

from hololab.node.colmap4d_dense_preview import dense_library_sources
from hololab.paths import user_data_dir

log = logging.getLogger(__name__)
_MAX_BYTES = 512 * 1024 * 1024
_MAX_ENTRY_BYTES = 64 * 1024 * 1024
_MAX_ENTRIES = 1024


class SourceChangedError(RuntimeError):
    """A scan overlapped a source update; do not persist a mixed generation."""


@lru_cache(maxsize=4)
def library_identity(library: ModuleType) -> tuple:
    # Include implementation bytes as editable installs may retain their version.
    source = Path(library.__file__)
    sources = [source, source.with_name("colmap_io.py")]
    v2_dir = source.parent / "v2"
    for v2_name in ("binary.py", "model.py", "schema.py"):
        cand = v2_dir / v2_name
        if cand.is_file():
            sources.append(cand)
    try:
        release = version("colmap4d")
    except PackageNotFoundError:
        release = "unpackaged"
    return (
        release,
        sys.version_info[:2],
        tuple((str(p.resolve()), hashlib.sha256(p.read_bytes()).hexdigest()) for p in sources),
        dense_library_sources(),
    )


def _stamp(path: Path) -> tuple:
    try:
        link = path.lstat()
    except FileNotFoundError:
        return (str(path), None)
    resolved = path.resolve()
    try:
        target = resolved.stat()
    except FileNotFoundError:
        target = None

    def fields(stat):
        if stat is None:
            return None
        return (
            stat.st_dev,
            stat.st_ino,
            stat.st_mode,
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
        )

    return (str(path), fields(link), str(resolved), fields(target))


def _v2_manifest_table_paths(directory: Path) -> list[Path]:
    """Read custom ``manifest.json["tables"]`` paths (including optional ``sensors``) safely."""
    mpath = directory / "manifest.json"
    if not mpath.is_file() or mpath.is_symlink():
        return []
    try:
        data = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict) or data.get("format") != "colmap4d.v2":
        return []
    tables = data.get("tables")
    if not isinstance(tables, dict):
        return []
    out: list[Path] = []
    root_resolved = directory.resolve()
    for name in sorted(tables):
        rel = tables[name]
        if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
            continue
        parts = rel.split("/")
        if any(part in ("", ".", "..") for part in parts):
            continue
        cand = directory.joinpath(*parts)
        try:
            cand.resolve().relative_to(root_resolved)
        except (OSError, ValueError):
            continue
        out.append(cand)
    return out


def scan_key(
    path: Path,
    part: str,
    parameters: tuple,
    implementation: tuple,
    extra_paths: tuple[Path, ...] = (),
) -> str | None:
    """Fingerprint dependencies by stat only; never scan point/pixel contents.

    Track all candidate table locations, including absent files, so adding a BIN
    that takes precedence over TXT (or a new sparse/0 directory) invalidates too.
    ctime/inode also detect replacement and same-size rewrites with restored mtime.
    Metadata includes the pixel tree because its result contains pixel byte sizes.
    Per-frame dense previews pass only the targeted image/ray/depth/RGB files in
    ``extra_paths`` so fingerprinting stays O(1).
    If a tree cannot be statted, bypass caching and let the library handle it.
    """
    try:
        root = path.absolute()
        dependencies = [_stamp(root)]
        stems = {
            "points": ("points3D", "points_t"),
            "cameras": ("cameras", "images", "times"),
            "metadata": ("cameras", "images", "times", "points3D", "points_t"),
            "tracks": ("points3D",),
        }[part]
        for directory in (root, root / "sparse", root / "sparse" / "0"):
            dependencies.append(_stamp(directory))
            # All table headers affect the library's choice of sparse directory.
            for stem in ("cameras", "images", "points3D"):
                for ext in ("bin", "txt"):
                    table = directory / f"{stem}.{ext}"
                    if stem not in stems:
                        dependencies.append((str(table), table.is_file()))
            for stem in stems:
                for ext in ("bin", "txt"):
                    dependencies.append(_stamp(directory / f"{stem}.{ext}"))
            dependencies.append(_stamp(directory / "manifest.json"))
            dependencies.append(_stamp(directory / "tracks.bin"))
            dependencies.append(_stamp(directory / "sensors.bin"))
            for custom_table in _v2_manifest_table_paths(directory):
                dependencies.append(_stamp(custom_table))
            if part != "points":
                dependencies.append(_stamp(directory / "time_meta.json"))
        if part == "metadata":
            pixels = root / "images"
            if not pixels.exists() and root.name == "0" and root.parent.name == "sparse":
                pixels = root.parent.parent / "images"
            elif not pixels.exists() and root.name == "sparse":
                pixels = root.parent / "images"
            dependencies.append(_stamp(pixels))
            if not pixels.is_symlink() and pixels.is_dir():
                dependencies.extend(_stamp(p) for p in sorted(pixels.rglob("*")))
        if extra_paths:
            dependencies.extend(_stamp(p) for p in extra_paths)
        identity = ("colmap4d-wire-v6", implementation, part, parameters, dependencies)
        return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    except (OSError, RuntimeError):
        return None


class FormatPreviewCache:
    """Cache exact JSON bytes with LRU eviction and per-process single flight.

    SQLite transactions coordinate storage/eviction across processes; FULL
    auto-vacuum releases evicted BLOB pages instead of growing the DB forever.
    Only rows in this cache's own database are ever deleted. Source generations
    are checked again after a cache read or scan, before serving/storing bytes.
    """

    def __init__(
        self,
        directory: Path | None = None,
        *,
        max_bytes: int = _MAX_BYTES,
        max_entry_bytes: int = _MAX_ENTRY_BYTES,
        max_entries: int = _MAX_ENTRIES,
    ) -> None:
        self.directory = directory or user_data_dir() / "node" / "format-preview-cache"
        self.max_bytes = max_bytes
        self.max_entry_bytes = max_entry_bytes
        self.max_entries = max_entries
        self._flights = [threading.Lock() for _ in range(32)]
        self._warned = False

    @contextmanager
    def _database(self) -> Iterator[sqlite3.Connection]:
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        connection = sqlite3.connect(self.directory / "scans-v1.sqlite3", timeout=2)
        try:
            connection.execute("PRAGMA auto_vacuum=FULL")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS scans "
                "(key TEXT PRIMARY KEY, body BLOB NOT NULL, digest TEXT NOT NULL, accessed INTEGER)"
            )
            with connection:
                yield connection
        finally:
            connection.close()

    def _unavailable(self, exc: Exception) -> None:
        if not self._warned:
            self._warned = True
            log.warning("format preview cache unavailable; serving uncached: %s", exc)

    def get(self, key: str) -> bytes | None:
        try:
            with self._database() as db:
                # Start the transaction before reading so an eviction cannot
                # race the LRU touch in another process.
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT body, digest FROM scans WHERE key=?", (key,)).fetchone()
                if row is None:
                    return None
                body, digest = row
                if len(body) > self.max_entry_bytes or hashlib.sha256(body).hexdigest() != digest:
                    db.execute("DELETE FROM scans WHERE key=?", (key,))
                    return None
                db.execute("UPDATE scans SET accessed=? WHERE key=?", (time.time_ns(), key))
                return body
        except (OSError, sqlite3.Error) as exc:
            self._unavailable(exc)
            return None

    def put(self, key: str, body: bytes) -> None:
        size = len(body)
        if size > min(self.max_bytes, self.max_entry_bytes) or self.max_entries < 1:
            return
        try:
            with self._database() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM scans WHERE key=?", (key,))
                total, count = db.execute(
                    "SELECT coalesce(sum(length(body)), 0), count(*) FROM scans"
                ).fetchone()
                while total + size > self.max_bytes or count >= self.max_entries:
                    oldest, length = db.execute(
                        "SELECT key, length(body) FROM scans ORDER BY accessed, key LIMIT 1"
                    ).fetchone()
                    db.execute("DELETE FROM scans WHERE key=?", (oldest,))
                    total -= length
                    count -= 1
                db.execute(
                    "INSERT INTO scans VALUES (?, ?, ?, ?)",
                    (key, body, hashlib.sha256(body).hexdigest(), time.time_ns()),
                )
        except (OSError, sqlite3.Error) as exc:
            self._unavailable(exc)

    def render(self, fingerprint: Callable[[], str | None], compute: Callable[[], bytes]) -> bytes:
        key = fingerprint()
        if key is None:
            return compute()
        with self._flights[int(key[:8], 16) % len(self._flights)]:
            body = self.get(key)
            if body is not None and fingerprint() == key:
                return body
            body = compute()
            if fingerprint() != key:
                raise SourceChangedError(
                    "Preview source changed during preparation; retry the request"
                )
            self.put(key, body)
            return body
