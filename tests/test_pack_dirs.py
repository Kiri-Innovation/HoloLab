"""Multi-pack-source scanner + NodeConfig backward-compat tests.

Covers:
    * ``scan_multi_packs`` iterates every root and reports ``source_dir``.
    * Conflict rule is first-wins with a warning.
    * ``NodeConfig`` loads a legacy ``packs_dir: /path`` config into a
      single-entry ``pack_dirs``.
    * ``NodeConfig`` with both ``packs_dir`` and ``pack_dirs`` merges
      the scalar onto the front of the list (first-wins semantics).
    * ``NodeConfig(pack_dirs=[])`` falls back to the default so an
      operator can't accidentally leave the node with zero pack roots.
"""

from __future__ import annotations

import asyncio
import sys
import textwrap
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml

from hololab.node.config import NodeConfig, load_node_config
from hololab.node.packs import scan_multi_packs, scan_packs
from hololab.node.runtime import (
    NodeRuntime,
    _coerce_pack_dirs_patch,
    _load_packs,
    _pack_watch_roots,
)


def _write_manifest(pack_dir: Path, name: str, version: str) -> None:
    pack_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / "manifest.yaml").write_text(
        textwrap.dedent(
            f"""\
            apiVersion: hololab.dev/v1
            kind: Algorithm
            name: {name}
            version: {version}
            description: test pack
            outputs:
              out:
                tags: [text]
            runtime:
              env: kiri
            exec:
              shell: "true"
            """
        )
    )


def test_repository_container_does_not_scan_outputs(tmp_path: Path) -> None:
    _write_manifest(tmp_path / "packs/arbitrary-directory", "real", "1.0.0")
    _write_manifest(tmp_path / "output/accidental", "output-copy", "1.0.0")
    _write_manifest(tmp_path / "other/accidental", "other-copy", "1.0.0")
    found = scan_packs(tmp_path)
    assert [(p.manifest.name, p.manifest.version) for p in found] == [("real", "1.0.0")]
    assert found[0].source_dir == tmp_path
    assert found[0].pack_dir == tmp_path / "packs/arbitrary-directory"


def test_legacy_container_skips_output_tree(tmp_path: Path) -> None:
    _write_manifest(tmp_path / "real", "real", "1.0.0")
    _write_manifest(tmp_path / "output/accidental", "output-copy", "1.0.0")
    assert [p.manifest.name for p in scan_packs(tmp_path)] == ["real"]


# ---------------------------------------------------------------------------
# Scanner
# ---------------------------------------------------------------------------


def test_scan_multi_packs_reports_source_dir(tmp_path: Path) -> None:
    root_a = tmp_path / "vendored"
    root_b = tmp_path / "user"
    _write_manifest(root_a / "alpha@0.1.0", "alpha", "0.1.0")
    _write_manifest(root_b / "beta@0.2.0", "beta", "0.2.0")

    packs = scan_multi_packs([root_a, root_b])
    by_name = {p.manifest.name: p for p in packs}

    assert set(by_name) == {"alpha", "beta"}
    assert by_name["alpha"].source_dir == root_a
    assert by_name["beta"].source_dir == root_b


def test_scan_multi_packs_first_wins(tmp_path: Path) -> None:
    """Same ``name@version`` in two roots → the earlier root keeps its
    pack, the later root's copy is silently dropped from the output.
    """

    root_a = tmp_path / "vendored"
    root_b = tmp_path / "user"
    _write_manifest(root_a / "shared@0.1.0", "shared", "0.1.0")
    _write_manifest(root_b / "shared@0.1.0", "shared", "0.1.0")

    packs = scan_multi_packs([root_a, root_b])
    assert len(packs) == 1
    assert packs[0].source_dir == root_a

    # Reverse order → root_b now wins because it's listed first.
    packs = scan_multi_packs([root_b, root_a])
    assert len(packs) == 1
    assert packs[0].source_dir == root_b


def test_scan_packs_records_source_dir(tmp_path: Path) -> None:
    """Single-root primitive tags every returned pack with its root.

    Mode 3 (directory of pack subdirectories) — the classic vendored layout.
    """

    _write_manifest(tmp_path / "solo@0.1.0", "solo", "0.1.0")
    packs = scan_packs(tmp_path)
    assert len(packs) == 1
    assert packs[0].source_dir == tmp_path
    assert packs[0].manifest_path == tmp_path / "solo@0.1.0" / "manifest.yaml"


# ---------------------------------------------------------------------------
# Polymorphic pack_dirs: precise file + index.html-style directory
# ---------------------------------------------------------------------------


def test_scan_packs_precise_file_entry(tmp_path: Path) -> None:
    """Mode 1 — pack_dirs entry points at a specific ``.yaml`` file.

    Lets one directory host several algorithms whose manifests sit
    alongside each other (``main.manifest.yaml``, ``variant.manifest.yaml``).
    """

    # Two manifests in the same folder — distinct names to prove the
    # scanner picks up the one we point at (not the other).
    _write_manifest(tmp_path, "first", "0.1.0")
    manifest_path = tmp_path / "manifest.yaml"
    manifest_path.rename(tmp_path / "first.manifest.yaml")
    _write_manifest(tmp_path, "second", "0.2.0")
    (tmp_path / "manifest.yaml").rename(tmp_path / "second.manifest.yaml")

    packs = scan_packs(tmp_path / "first.manifest.yaml")
    assert len(packs) == 1
    assert packs[0].manifest.name == "first"
    assert packs[0].manifest.version == "0.1.0"
    assert packs[0].manifest_path == tmp_path / "first.manifest.yaml"
    assert packs[0].source_dir == tmp_path / "first.manifest.yaml"


def test_scan_packs_index_html_dir(tmp_path: Path) -> None:
    """Mode 2 — pack_dirs entry is a directory that directly contains
    ``manifest.yaml``. The directory IS the pack; no subdir walk.
    """

    _write_manifest(tmp_path, "hello", "0.1.0")
    # Prove that any sibling files are ignored — only the manifest matters.
    (tmp_path / "run.sh").write_text("#!/bin/sh\necho hi\n")

    packs = scan_packs(tmp_path)
    assert len(packs) == 1
    assert packs[0].manifest.name == "hello"
    assert packs[0].manifest_path == tmp_path / "manifest.yaml"
    assert packs[0].source_dir == tmp_path


def test_scan_packs_dir_name_no_longer_required(tmp_path: Path) -> None:
    """Under the polymorphic contract, the ``name@version`` directory
    naming convention is optional — identity comes from manifest content.
    """

    # Directory named freely; manifest inside still declares its own name.
    freeform = tmp_path / "any-name-i-want"
    _write_manifest(freeform, "actual-name", "1.2.3")

    packs = scan_packs(tmp_path)
    assert len(packs) == 1
    assert packs[0].manifest.name == "actual-name"
    assert packs[0].manifest.version == "1.2.3"


def test_scan_packs_bad_file_suffix_rejected(tmp_path: Path) -> None:
    """A pack_dirs entry pointing at a non-.yaml file is skipped."""

    bogus = tmp_path / "not-a-manifest.txt"
    bogus.write_text("nope")
    assert scan_packs(bogus) == []


def test_scan_multi_packs_mixed_modes(tmp_path: Path) -> None:
    """Three different pack_dirs modes in one list all deliver packs
    into the same catalog with correct ``manifest_path`` on each.
    """

    # Mode 3: dir with subdirs
    legacy_root = tmp_path / "vendored"
    _write_manifest(legacy_root / "vendored-pack@0.1.0", "vendored-pack", "0.1.0")

    # Mode 2: dir with top-level manifest.yaml
    colocated = tmp_path / "colocated-pack"
    _write_manifest(colocated, "colocated-pack", "0.1.0")

    # Mode 1: precise .yaml file (in a shared folder)
    shared = tmp_path / "shared"
    shared.mkdir()
    _write_manifest(shared, "algo-a", "0.1.0")
    (shared / "manifest.yaml").rename(shared / "algo-a.manifest.yaml")

    packs = scan_multi_packs([legacy_root, colocated, shared / "algo-a.manifest.yaml"])
    names = {p.manifest.name for p in packs}
    assert names == {"vendored-pack", "colocated-pack", "algo-a"}

    by_name = {p.manifest.name: p for p in packs}
    assert by_name["vendored-pack"].manifest_path.name == "manifest.yaml"
    assert by_name["colocated-pack"].manifest_path == colocated / "manifest.yaml"
    assert by_name["algo-a"].manifest_path == shared / "algo-a.manifest.yaml"


# ---------------------------------------------------------------------------
# NodeConfig backward compatibility
# ---------------------------------------------------------------------------


def test_load_legacy_packs_dir_scalar(tmp_path: Path) -> None:
    """A config that predates ``pack_dirs`` still loads and behaves.

    The legacy scalar is promoted to a single-entry list; the scalar
    itself is cleared so the next write doesn't carry the deprecated
    key forward.
    """

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump({"packs_dir": str(tmp_path / "legacy-packs")}))
    cfg = load_node_config(cfg_path)
    assert cfg.pack_dirs == [tmp_path / "legacy-packs"]
    assert cfg.packs_dir is None


def test_scalar_prepends_when_both_present(tmp_path: Path) -> None:
    """The legacy scalar wins the front slot — first-wins across dirs
    means the pre-migration behavior (what the scalar pointed at) stays
    the primary root."""

    cfg = NodeConfig.model_validate(
        {
            "packs_dir": str(tmp_path / "legacy"),
            "pack_dirs": [str(tmp_path / "user"), str(tmp_path / "team")],
        }
    )
    assert cfg.pack_dirs == [
        tmp_path / "legacy",
        tmp_path / "user",
        tmp_path / "team",
    ]
    assert cfg.packs_dir is None


def test_scalar_dedup_when_already_in_list(tmp_path: Path) -> None:
    """If the scalar matches an existing pack_dirs entry, position is
    preserved (no duplicate)."""

    shared = tmp_path / "shared"
    cfg = NodeConfig.model_validate(
        {
            "packs_dir": str(shared),
            "pack_dirs": [str(shared), str(tmp_path / "other")],
        }
    )
    assert cfg.pack_dirs == [shared, tmp_path / "other"]


def test_empty_pack_dirs_falls_back_to_default(tmp_path: Path) -> None:
    """Explicit ``pack_dirs: []`` should never leave the node with zero
    roots — the validator restores the default so the scan still works.
    """

    cfg = NodeConfig.model_validate({"pack_dirs": []})
    assert len(cfg.pack_dirs) == 1


# ---------------------------------------------------------------------------
# Pack watcher startup — regression for the silent-crash bug where the
# watch loop's ``root.mkdir(exist_ok=True)`` raised ``FileExistsError``
# on a precise-file pack_dirs entry, so the whole ``awatch`` never ran
# and manifest edits stopped propagating until a node restart.
# ---------------------------------------------------------------------------


def test_pack_watch_roots_creates_missing_directory_entries(tmp_path: Path) -> None:
    """Dir entries that don't exist yet are auto-created so the watcher
    can bind to them on first registration."""

    fresh = tmp_path / "fresh-dir"
    assert not fresh.exists()
    roots = _pack_watch_roots([fresh])
    assert fresh.is_dir()
    assert roots == [fresh]


def test_pack_watch_roots_handles_file_entry_via_parent(tmp_path: Path) -> None:
    """Precise-file entries — a real ``.manifest.yaml`` path — must NOT
    crash the watcher (``mkdir`` on an existing file raises
    ``FileExistsError`` even with ``exist_ok=True``). The watcher binds
    to the file's parent directory instead; ``awatch`` fires on any
    change inside and the loop re-scans the full ``pack_dirs``.
    """

    holder = tmp_path / "holder"
    holder.mkdir()
    manifest_file = holder / "custom.manifest.yaml"
    manifest_file.write_text("apiVersion: hololab.dev/v1\nname: x\n")

    roots = _pack_watch_roots([manifest_file])
    assert roots == [holder]


def test_pack_watch_roots_deduplicates_parents(tmp_path: Path) -> None:
    """Multiple precise-file entries in the same directory collapse to
    one watched parent so ``awatch`` doesn't receive duplicates."""

    holder = tmp_path / "holder"
    holder.mkdir()
    (holder / "a.manifest.yaml").write_text("")
    (holder / "b.manifest.yaml").write_text("")

    roots = _pack_watch_roots([holder / "a.manifest.yaml", holder / "b.manifest.yaml"])
    assert roots == [holder]


def test_pack_watch_roots_mixed_dir_and_file(tmp_path: Path) -> None:
    """Real-world config: some directory roots, some precise-file
    entries — the watcher startup must succeed for all of them.
    """

    dir_root = tmp_path / "vendored"
    file_holder = tmp_path / "sharp"
    file_holder.mkdir()
    manifest = file_holder / "recipe.manifest.yaml"
    manifest.write_text("")

    roots = _pack_watch_roots([dir_root, manifest])
    assert dir_root.is_dir()  # auto-created
    assert roots == [dir_root, file_holder]


def test_pack_watcher_rescans_and_pushes_manifest_viewer_edits(tmp_path: Path, monkeypatch) -> None:
    """One filesystem event refreshes the catalog payload, including viewers."""

    root = tmp_path / "packs"
    install_root = tmp_path / "installed"
    runtime = NodeRuntime(
        NodeConfig(
            pack_dirs=[root],
            install_dir=install_root,
            workspace_root=tmp_path / "work",
        )
    )
    runtime._packs = _load_packs(runtime._config.pack_scan_dirs)
    runtime._ws = object()
    runtime._safe_send = AsyncMock()
    runtime._send = runtime._safe_send
    runtime._refresh_environment_evidence = AsyncMock()

    _write_manifest(root / "probe@0.0.1", "probe", "0.0.1")
    manifest = root / "probe@0.0.1/manifest.yaml"
    manifest.write_text(
        manifest.read_text()
        + textwrap.dedent(
            """\
            node_viewers:
            - id: live
              renderer: iframe
              entry: viewer.html
            """
        )
    )

    async def fake_awatch(*roots, **kwargs):
        from hololab.type_registry import BUNDLED_ROOT

        assert roots == (install_root, root, BUNDLED_ROOT / "types")
        assert kwargs == {"recursive": True, "step": 250}
        yield {("added", str(manifest))}
        await asyncio.Event().wait()

    monkeypatch.setitem(sys.modules, "watchfiles", types.SimpleNamespace(awatch=fake_awatch))

    async def exercise() -> None:
        sent = asyncio.Event()

        async def send(*args):
            sent.set()

        runtime._safe_send.side_effect = send
        task = asyncio.create_task(runtime._pack_watch_loop())
        try:
            await asyncio.wait_for(sent.wait(), timeout=30)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(exercise())
    update = runtime._safe_send.await_args.args[1]
    probe = next(pack for pack in update.packs if pack.name == "probe")
    assert probe.manifest_hash


# ---------------------------------------------------------------------------
# node_config_set PATCH validator — used to hard-reject file entries;
# now accepts them (as the runtime already does at startup) so an
# operator whose config already includes precise-file entries can
# submit legal patches.
# ---------------------------------------------------------------------------


def test_coerce_pack_dirs_patch_accepts_file_entry(tmp_path: Path) -> None:
    manifest = tmp_path / "shared" / "algo.manifest.yaml"
    manifest.parent.mkdir()
    manifest.write_text("")

    out = _coerce_pack_dirs_patch([str(manifest)])
    assert out == [manifest]


def test_coerce_pack_dirs_patch_rejects_non_yaml_file(tmp_path: Path) -> None:
    stray = tmp_path / "notes.txt"
    stray.write_text("nope")

    with pytest.raises(ValueError, match="\\.yaml / \\.yml"):
        _coerce_pack_dirs_patch([str(stray)])


def test_coerce_pack_dirs_patch_creates_missing_dir(tmp_path: Path) -> None:
    """Fresh operator registration: dir entry that doesn't exist yet
    gets created so the first scan doesn't crash on ``is_dir()``."""

    fresh = tmp_path / "fresh"
    _coerce_pack_dirs_patch([str(fresh)])
    assert fresh.is_dir()


def test_coerce_pack_dirs_patch_rejects_relative(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="must be absolute"):
        _coerce_pack_dirs_patch(["relative/path"])


def test_coerce_pack_dirs_patch_rejects_empty(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="non-empty list"):
        _coerce_pack_dirs_patch([])


def test_coerce_pack_dirs_patch_mixed_dir_and_file(tmp_path: Path) -> None:
    """The real bug: an operator's live config has BOTH directory roots
    and precise-file entries. Submitting that exact list back through
    the PATCH endpoint must succeed — otherwise the operator can't
    trigger a pack rescan without dropping their file entries."""

    dir_root = tmp_path / "vendored"
    dir_root.mkdir()
    holder = tmp_path / "sharp"
    holder.mkdir()
    manifest = holder / "recipe.manifest.yaml"
    manifest.write_text("")

    out = _coerce_pack_dirs_patch([str(dir_root), str(manifest)])
    assert out == [dir_root, manifest]


def test_shared_sources_discover_both_kinds_and_respect_boundaries(tmp_path):
    import json

    from hololab.type_registry import TypeRegistry

    root = tmp_path / "source"
    _write_manifest(root / "a/shared-algorithm", "same", "1.0.0")
    _write_manifest(root / "a/shared-algorithm/inside", "inside", "1.0.0")
    _write_manifest(root / "b/any/deep-algorithm", "deep", "1.0.0")
    _write_manifest(root / "b/any/deep-algorithm-copy", "same", "1.0.0")
    _write_manifest(root / "b/any/too/deep", "too-deep", "1.0.0")
    _write_manifest(root / "a/output/ignored", "output-copy", "1.0.0")
    _write_manifest(root / "cache/result", "cache-copy", "1.0.0")
    _write_manifest(root / "b/fixtures/stub", "fixture-copy", "1.0.0")
    _write_manifest(tmp_path / "external", "symlink-copy", "1.0.0")
    (root / "link").symlink_to(tmp_path / "external", target_is_directory=True)

    def write_type(relative, content):
        directory = root / relative
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "manifest.yaml"
        path.write_text(content)
        return path

    type_path = write_type("a/adjacent-type", "kind: Type\nname: adjacent\nsummary: info.py:main\n")
    hook = type_path.with_name("info.py")
    hook.write_text("raise AssertionError('discovery must not import hooks')\n")
    write_type("b/any/deep-type", "kind: TypeSet\ntypes: [{name: deep-type}]\n")
    write_type("a/adjacent-type/nested", "name: inside-type\n")
    write_type("a/duplicate", "name: adjacent\n")
    write_type("a/legacy", "name: legacy\n")
    write_type("a/multi", "kind: Type\nname: multi\n---\nkind: Algorithm\n")
    write_type("b/fixtures/fake", "kind: Type\nname: ignored\n")

    _write_manifest(root / "installed/content/nested", "installed", "2.0.0")
    write_type("installed/content/embedded", "kind: Type\nname: embedded\n")
    receipt = root / "installed/.hololab-install.json"
    receipt.write_text(json.dumps({"release": {"manifest": "nested/manifest.yaml"}}))

    packs = scan_multi_packs([root, root / "a"])
    assert {p.manifest.name for p in packs} == {"same", "deep", "installed"}
    winner = next(p for p in packs if p.manifest.name == "same")
    assert winner.pack_dir == root / "a/shared-algorithm"
    assert len(winner.shadowed) == 1
    registry = TypeRegistry([root], bundled=False)
    assert set(registry.definitions) == {"adjacent", "legacy", "deep-type"}
    assert registry.get("adjacent").directory == type_path.parent
    generation = registry.generation
    hook.write_text("raise AssertionError('edited asset')\n")
    assert registry.generation == generation
    assert registry.reload() != generation
    assert set(TypeRegistry([type_path], bundled=False).definitions) == {"adjacent"}
    assert not TypeRegistry(
        [root / "installed/content/embedded/manifest.yaml"], bundled=False
    ).definitions


def test_pack_asset_requests_use_inventory_and_watcher(tmp_path, monkeypatch):
    import threading
    import time

    from fastapi.testclient import TestClient

    import hololab.node.packs as packs
    from hololab.node.fileserver import create_fileserver_app

    pack_dir = tmp_path / "packs" / "group" / "nested" / "pack"
    _write_manifest(pack_dir, "viewer", "1.0.0")
    (pack_dir / "preview.js").write_text("preview resource")
    root = tmp_path / "packs"
    scan_count = 0
    watcher_ready = threading.Event()
    original_scan = packs.scan_multi_packs

    def scan(sources):
        nonlocal scan_count
        result = original_scan(sources)
        scan_count += 1
        if scan_count == 2:
            watcher_ready.set()
        return result

    monkeypatch.setattr(packs, "scan_multi_packs", scan)
    with TestClient(create_fileserver_app(workspace_root=tmp_path, pack_dirs=[root])) as client:
        assert watcher_ready.wait(8)
        for _ in range(4):
            assert client.get("/_pack/viewer/1.0.0/preview.js").text == "preview resource"
        assert scan_count == 2
        _write_manifest(pack_dir, "viewer", "1.1.0")
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if client.get("/_pack/viewer/1.1.0/preview.js").status_code == 200:
                break
            time.sleep(0.1)
        else:
            pytest.fail("pack asset inventory did not refresh")
        assert client.get("/_pack/viewer/1.0.0/preview.js").status_code == 404
