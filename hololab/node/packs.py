"""Load algorithm packs from the shared pack source discovery layer."""

from __future__ import annotations

import tempfile
import uuid
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path

from hololab.logging import get_logger
from hololab.manifest import Manifest, load_manifest
from hololab.pack_discovery import discover
from hololab.package_identity import package_key

log = get_logger("node.packs")


@dataclass(frozen=True)
class LoadedPack:
    """One successfully loaded pack.

    ``manifest_path`` is the resolved absolute path of the manifest.yaml
    (the frontend uses it directly for "Jump to source" — no more
    ``{dir}/{name}@{version}/manifest.yaml`` guessing).

    ``pack_dir`` is the manifest's own directory (``manifest_path.parent``).

    ``source_dir`` is the pack_dirs entry the pack came from, as configured
    by the operator — can be a file path (precise-file mode) or a directory.
    The frontend renders it in the palette so an operator can tell where
    each pack originates.
    """

    manifest: Manifest
    pack_dir: Path
    manifest_path: Path
    manifest_hash: str
    source_dir: Path
    bundled_identity: dict | None = None
    shadowed: tuple[LoadedPack, ...] = ()
    environment_inventory_id: str = field(default_factory=lambda: uuid.uuid4().hex, compare=False)

    @cached_property
    def inventory_content(self) -> dict | None:
        """Keep the reported code hash bound to this scan's identity."""
        return self.content

    def locations(self, content: dict | None = None) -> list[dict]:
        """Reuse manifest hashes; never walk shadowed content on startup.

        code_sha256 is current measured content, not a publication receipt.
        Equal manifest hashes alone do not prove equal code.
        """
        return [
            {
                "pack_dir": str(pack.manifest_path.resolve().parent),
                "manifest_path": str(pack.manifest_path.resolve()),
                "root_abs": str(pack.package_root.resolve()),
                "source_dir": str(pack.source_dir.resolve()),
                "source_type": "community_install"
                if pack.publication
                else "bundled"
                if pack.bundled_identity
                else "source_scan",
                "effective": index == 0,
                "manifest_hash": pack.manifest_hash,
                "code_sha256": content.get("sha256") if index == 0 and content else None,
            }
            for index, pack in enumerate((self, *self.shadowed))
        ]

    @property
    def origin(self) -> str:
        if self.bundled_identity is not None:
            return "bundled"
        return "registry" if self.publication else "local"

    @property
    def package_root(self) -> Path:
        from hololab.content_scope import resolve_root

        return resolve_root(self.manifest_path, self.manifest.root)

    @property
    def publication(self):
        from hololab.pack_install import publication_info

        return publication_info(self.manifest_path)

    @property
    def content(self) -> dict | None:
        """Calculate identity and included-content facts in one scoped walk."""
        from hololab.content_scope import Baselines, capture

        try:
            with tempfile.TemporaryDirectory(prefix="hololab-pack-identity-") as directory:
                record = capture(self.manifest_path, Baselines(Path(directory)), refresh_cold=True)
            content = record["content"]["stats"]
            return {
                "sha256": record["sha256"],
                "files": content["files"],
                "bytes": content["bytes"],
                "root_abs": record["path"],
                "hot": record["content"]["hot"],
                "cold": record["content"]["cold"],
                "excluded": record["content"]["excluded"],
                "top_level": record["content"]["top_level"],
                "tree": record["content"]["tree"],
            }
        except Exception as exc:
            log.warning(
                "pack content identity unavailable",
                manifest=str(self.manifest_path),
                error=str(exc),
            )
            return None

    @property
    def code_sha256(self) -> str | None:
        """Calculate the publication-compatible identity without a receipt."""
        content = self.content
        return content["sha256"] if content else None


def _load_manifest_safely(manifest_path: Path) -> tuple[Manifest, str] | None:
    """Load ``manifest_path``; log + return None on failure."""

    try:
        loaded = load_manifest(manifest_path)
    except Exception as exc:
        log.warning("pack manifest load failed", manifest=str(manifest_path), error=str(exc))
        return None
    from hololab.bundled import BundledPackageError, reject_builtin

    # A user supplied source must never claim the reserved scope.  Do not
    # quietly make this a first-wins conflict: the operator needs to know a
    # local copy/symlink cannot replace a shipped package.
    try:
        reject_builtin(loaded[0].name)
    except BundledPackageError as exc:
        log.error(
            "reserved bundled namespace in user pack source",
            manifest=str(manifest_path),
            error=str(exc),
        )
        raise
    return loaded


def scan_packs(pack_source: Path) -> list[LoadedPack]:
    """Parse algorithm candidates using the independent algorithm schema."""
    out = []
    for candidate in discover(pack_source):
        if candidate.kind != "Algorithm":
            continue
        loaded = _load_manifest_safely(candidate.path)
        if loaded is not None:
            manifest, sha = loaded
            out.append(
                LoadedPack(manifest, candidate.path.parent, candidate.path, sha, pack_source)
            )
    return out


def scan_multi_packs(pack_dirs: list[Path]) -> list[LoadedPack]:
    """Scan every entry in ``pack_dirs`` in order and dedup by ``name@version``.

    Conflict rule: **first-wins**. If the same ``name@version`` appears in
    more than one source, the earliest entry keeps the pack and later
    duplicates are dropped with a warning. Reason: operators add custom
    sources at the end of the list to *extend*, not shadow, vendored
    packs — letting a stray user copy silently override a validated
    production pack is the opposite of what the "custom_nodes"-style
    contract promises.
    """

    seen: dict[tuple[str, str], LoadedPack] = {}
    for source in pack_dirs:
        for pack in scan_packs(source):
            key = (pack.manifest.name, pack.manifest.version)
            if key in seen:
                log.warning(
                    "pack ignored — duplicate of an earlier source",
                    name=pack.manifest.name,
                    version=pack.manifest.version,
                    kept=str(seen[key].manifest_path),
                    ignored=str(pack.manifest_path),
                )
                winner = seen[key]
                # Overlapping scan roots / symlinks are one physical copy.
                if pack.manifest_path.resolve() not in {
                    item.manifest_path.resolve() for item in (winner, *winner.shadowed)
                }:
                    seen[key] = replace(winner, shadowed=(*winner.shadowed, pack))
                continue
            seen[key] = pack
    canonical = {}
    for raw, pack in seen.items():
        key = package_key(*raw)
        previous = canonical.get(key)
        if previous and previous.manifest_path.resolve() != pack.manifest_path.resolve():
            log.error(
                "ambiguous package aliases; dispatch disabled",
                identity=key,
                first=str(previous.manifest_path),
                second=str(pack.manifest_path),
            )
        canonical[key] = pack
    # Retain both spellings so inventory and runtime can reject ambiguity.
    return list(seen.values())
