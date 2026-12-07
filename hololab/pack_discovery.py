"""Find and classify source manifests without loading pack implementations."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import yaml

from hololab.logging import get_logger
from hololab.package_identity import parse_spec

log = get_logger("pack.discovery")

MAX_DEPTH = 3
IGNORED_DIRS = frozenset(
    {
        "artifacts",
        "build",
        "cache",
        "caches",
        "data",
        "datasets",
        "dist",
        "fixture",
        "fixtures",
        "node_modules",
        "output",
        "outputs",
        "runs",
        "test",
        "testdata",
        "tests",
        "tmp",
        "venv",
        "weights",
        "workspace",
        "workspaces",
        "__pycache__",
    }
)


def ignored(name: str) -> bool:
    return (
        name.startswith(".")
        or name.lower() in IGNORED_DIRS
        or name.lower().endswith(("-cache", "-env"))
    )


@dataclass(frozen=True)
class SourceManifest:
    path: Path
    kind: str
    data: dict


def discover(source: Path) -> Iterator[SourceManifest]:
    # The install module depends on the algorithm scanner for local lookup.
    from hololab.pack_install import RECEIPT, installed_manifest

    def classify(path: Path, *, installed: bool = False) -> Iterator[SourceManifest]:
        try:
            data = yaml.safe_load(path.read_bytes())
        except (OSError, ValueError, yaml.YAMLError) as exc:
            log.warning("source manifest read failed", manifest=str(path), error=str(exc))
            return
        if not isinstance(data, dict):
            return
        kind = data.get("kind", "Type")
        if kind == "Algorithm" or (not installed and kind in ("Type", "TypeSet")):
            yield SourceManifest(path, kind, data)

    if source.is_file():
        if source.suffix in (".yaml", ".yml"):
            # A precise-file source can still refer into an installation.
            resolved = source.resolve()
            installed = any((parent / RECEIPT).is_file() for parent in resolved.parents)
            yield from classify(source, installed=installed)
        return
    if source.is_symlink() or not source.is_dir():
        return
    if any((parent / RECEIPT).is_file() for parent in source.resolve().parents):
        return

    def walk(directory: Path, depth: int, limit: int) -> Iterator[tuple[int, SourceManifest]]:
        if (directory / RECEIPT).is_file():
            try:
                manifest = installed_manifest(directory)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                log.warning(
                    "installation receipt read failed", directory=str(directory), error=str(exc)
                )
                return
            if manifest is not None and manifest.is_file():
                for candidate in classify(manifest, installed=True):
                    yield depth, candidate
            return

        manifest = directory / "manifest.yaml"
        if manifest.is_file() or manifest.is_symlink():
            if not manifest.is_symlink():
                for candidate in classify(manifest):
                    yield depth, candidate
            # A manifest marks a package boundary even if its YAML is invalid.
            return

        # Preserve shallow legacy matches inside nested checkouts without
        # discovering new packs across repository boundaries.
        if depth and (directory / ".git").exists():
            limit = min(limit, 3 if directory.relative_to(source).parts[0] == "packs" else 2)
        if depth >= limit:
            return
        try:
            children = sorted(directory.iterdir())
        except OSError as exc:
            log.warning("source directory read failed", directory=str(directory), error=str(exc))
            return
        for child in children:
            if (
                depth == 0
                and not child.name.startswith(".")
                and ignored(child.name)
                and child.is_dir()
                and not child.is_symlink()
            ):
                # Registry publisher scopes may also be names ignored for source discovery.
                try:
                    releases = sorted(child.iterdir())
                except OSError as exc:
                    log.warning(
                        "source directory read failed", directory=str(child), error=str(exc)
                    )
                    continue
                for release_dir in releases:
                    try:
                        parse_spec(f"{child.name}/{release_dir.name}")
                    except ValueError:
                        continue
                    if (
                        release_dir.is_dir()
                        and not release_dir.is_symlink()
                        and (release_dir / RECEIPT).is_file()
                    ):
                        yield from walk(release_dir, depth + 2, limit)
                continue
            if (
                child.name != "assets"
                and not ignored(child.name)
                and not child.is_symlink()
                and child.is_dir()
            ):
                yield from walk(child, depth + 1, limit)

    def legacy_priority(item: tuple[int, SourceManifest]) -> int:
        depth, candidate = item
        top = candidate.path.relative_to(source).parts[0]
        if candidate.kind == "Algorithm":
            # Keep the former packs/ layout and shallow scans ahead of new matches.
            if top == "packs":
                return 0
            if depth <= 2 and top != "types":
                return 1
        elif top == "types" and depth == 2:
            return 0
        return 2

    container = source / "packs"
    has_container = container.is_dir() and not container.is_symlink()
    for depth, candidate in sorted(walk(source, 0, MAX_DEPTH), key=legacy_priority):
        if (
            has_container
            and depth
            and candidate.kind == "Algorithm"
            and candidate.path.relative_to(source).parts[0] != "packs"
        ):
            continue
        yield candidate
