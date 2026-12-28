from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import watchfiles as real_watchfiles
from fastapi.testclient import TestClient

from hololab.gateway.app import create_app
from hololab.gateway.library_config import LibraryConfig
from hololab.gateway.workflow_files import WorkflowDocument, WorkflowFiles, write_document
from hololab.gateway.workflows import WorkflowGraph, WorkflowStore
from hololab.node.config import NodeConfig, write_node_config
from hololab.node.fileserver import create_fileserver_app
from hololab.node.runtime import NodeRuntime, _load_packs
from hololab.persistence.db import open_database
from hololab.protocol import decode, encode
from hololab.protocol.messages import CapabilityReq, PackReloadReq
from hololab.watch_utils import is_watch_resource_error, resilient_awatch
from tests.test_pack_dirs import _write_manifest


class _FakeWatchfilesRustError(RuntimeError):
    """Mimics watchfiles.WatchfilesRustInternalError (RuntimeError subclass)."""


def _touch_advance(path: Path, text: str, delta_s: int = 2) -> None:
    """Write *text* and advance integer mtime so PollWatcher always sees it."""
    before = path.stat().st_mtime if path.exists() else 0.0
    path.write_text(text)
    now = max(path.stat().st_mtime, before) + delta_s
    os.utime(path, (now, now))


def _write_declared_manifest(pack_dir: Path, name: str, version: str, note: str = "v1") -> Path:
    pack_dir.mkdir(parents=True, exist_ok=True)
    manifest = pack_dir / "manifest.yaml"
    manifest.write_text(
        f"""\
apiVersion: hololab.dev/v1
kind: Algorithm
name: {name}
version: {version}
description: {note}
runtime:
  env: kiri
requires:
  packages:
    - pytest
exec:
  shell: "true"
inputs: {{}}
outputs:
  out:
    tags: [text]
"""
    )
    return manifest


def test_is_watch_resource_error_recognises_rust_and_os_errors():
    assert is_watch_resource_error(
        _FakeWatchfilesRustError(
            "Error creating recommended watcher: Too many open files (os error 24)"
        )
    )
    assert is_watch_resource_error(
        _FakeWatchfilesRustError(
            "inotify watch limit reached: No space left on device (os error 28)"
        )
    )
    assert is_watch_resource_error(OSError(24, "Too many open files"))
    assert is_watch_resource_error(OSError(28, "No space left on device"))
    assert not is_watch_resource_error(ValueError("unrelated parse error"))


@pytest.mark.asyncio
async def test_resilient_awatch_falls_back_to_polling_on_emfile_and_recovers_native(
    tmp_path: Path, monkeypatch
):
    native_available = False
    modes: list[tuple[str, str | None]] = []
    reconciles = 0
    polling_yielded = asyncio.Event()
    native_yielded = asyncio.Event()
    stop = asyncio.Event()
    probe_stop_events: list[object] = []

    async def fake_awatch(*roots, **kwargs):
        nonlocal native_available
        force_polling = kwargs.get("force_polling")
        rust_timeout = kwargs.get("rust_timeout")
        if force_polling is False and rust_timeout == 1:
            probe_stop_events.append(kwargs.get("stop_event"))
            if not native_available:
                raise _FakeWatchfilesRustError(
                    "Error creating recommended watcher: Too many open files (os error 24)"
                )
            yield set()
            return
        if not force_polling:
            if not native_available:
                raise _FakeWatchfilesRustError(
                    "Error creating recommended watcher: Too many open files (os error 24)"
                )
            yield {("modified", str(tmp_path / "native.yaml"))}
            native_yielded.set()
            await stop.wait()
            return
        # Polling mode: first empty tick triggers reconcile, second emits a change,
        # third timeout tick triggers the native recovery probe.
        yield set()
        yield {("modified", str(tmp_path / "polled.yaml"))}
        polling_yielded.set()
        while not stop.is_set():
            await asyncio.sleep(0.02)
            yield set()

    monkeypatch.setitem(sys.modules, "watchfiles", types.SimpleNamespace(awatch=fake_awatch))

    async def on_recovered():
        nonlocal reconciles
        reconciles += 1

    seen: list[set[tuple[str, str]]] = []

    async def consume():
        async for batch in resilient_awatch(
            lambda: [tmp_path],
            name="test watcher",
            poll_delay_ms=50,
            recovery_interval_s=0.05,
            max_recovery_interval_s=0.1,
            retry_delay_s=0.01,
            stop_event=stop,
            on_mode_change=lambda m, e: modes.append((m, str(e) if e else None)),
            on_recovered=on_recovered,
            recursive=True,
            step=50,
        ):
            seen.append(batch)

    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(polling_yielded.wait(), timeout=5)
        assert (
            "polling",
            "Error creating recommended watcher: Too many open files (os error 24)",
        ) in modes
        assert reconciles == 1
        native_available = True
        await asyncio.wait_for(native_yielded.wait(), timeout=5)
        stop.set()
        await asyncio.wait_for(task, timeout=5)
    finally:
        stop.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert any(path.endswith("polled.yaml") for batch in seen for _, path in batch)
    assert any(path.endswith("native.yaml") for batch in seen for _, path in batch)
    assert reconciles >= 2
    assert any(ev is stop for ev in probe_stop_events)
    assert modes[-1] == ("native", None)


@pytest.mark.asyncio
async def test_resilient_awatch_retries_failed_reconcile_after_mid_run_error(
    tmp_path: Path, monkeypatch
):
    native_calls = 0
    reconcile_attempts = 0
    reconcile_succeeded = asyncio.Event()
    stop = asyncio.Event()

    async def fake_awatch(*roots, **kwargs):
        nonlocal native_calls
        if kwargs.get("force_polling"):
            while not stop.is_set():
                await asyncio.sleep(0.02)
                yield set()
            return
        native_calls += 1
        if native_calls == 1:
            yield {("modified", str(tmp_path / "initial.yaml"))}
            raise _FakeWatchfilesRustError("No space left on device (os error 28)")
        raise _FakeWatchfilesRustError("No space left on device (os error 28)")

    monkeypatch.setitem(sys.modules, "watchfiles", types.SimpleNamespace(awatch=fake_awatch))

    async def flaky_reconcile():
        nonlocal reconcile_attempts
        reconcile_attempts += 1
        if reconcile_attempts == 1:
            raise RuntimeError("no gateway connection")
        reconcile_succeeded.set()

    seen = []

    async def consume():
        async for batch in resilient_awatch(
            lambda: [tmp_path],
            name="mid-run test",
            poll_delay_ms=50,
            recovery_interval_s=60.0,
            retry_delay_s=0.02,
            max_retry_delay_s=0.05,
            stop_event=stop,
            on_recovered=flaky_reconcile,
        ):
            seen.append(batch)

    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(reconcile_succeeded.wait(), timeout=5)
        assert reconcile_attempts == 2
        assert len(seen) == 1
    finally:
        stop.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def test_pack_watcher_emfile_fallback_keeps_inventory_catalog_and_capability_consistent(
    tmp_path: Path, monkeypatch
):
    """End-to-end: inotify EMFILE -> polling fallback -> manifest edit ->
    automatic packs_updated + environment_updated -> catalog and capability check match.
    """

    packs_root = tmp_path / "packs"
    install_root = tmp_path / "installed"
    manifest = _write_declared_manifest(packs_root / "demo@1.0.0", "demo/probe", "1.0.0", "v1")

    def emfile_native_awatch(*roots, **kwargs):
        if not kwargs.get("force_polling"):

            async def _fail():
                raise _FakeWatchfilesRustError(
                    "Error creating recommended watcher: Too many open files (os error 24)"
                )
                yield set()  # pragma: no cover

            return _fail()
        # Speed up polling slightly in tests while using the real watchfiles PollWatcher.
        kwargs["poll_delay_ms"] = 150
        kwargs["rust_timeout"] = 250
        return real_watchfiles.awatch(*roots, **kwargs)

    monkeypatch.setitem(
        sys.modules, "watchfiles", types.SimpleNamespace(awatch=emfile_native_awatch)
    )

    app = create_app(
        db_path=tmp_path / "gateway.sqlite",
        library_config=LibraryConfig(staging_root=tmp_path / "staging"),
        workflows_dir=tmp_path / "workflows",
        workflow_config_path=tmp_path / "workflows.json",
    )

    cfg = NodeConfig(
        node_name="emfile-node",
        pack_dirs=[packs_root],
        installed_packs=install_root,
        workspace_root=tmp_path / "work",
    )
    runtime = NodeRuntime(cfg, config_path=tmp_path / "config.yaml")
    runtime._packs = _load_packs(cfg.pack_scan_dirs)

    async def fake_env_report(manifest_obj, **kwargs):
        return {
            "status": "satisfied",
            "issues": [],
            "note": manifest_obj.description,
            "environment_covered": True,
            "runtime_verified": True,
        }

    runtime._environment_report = fake_env_report

    with TestClient(app) as client, client.websocket_connect("/ws/node") as ws:
        # Register initial inventory through the real gateway WebSocket protocol.
        async def setup_initial():
            await runtime._refresh_environment_evidence(send_update=False)
            return runtime._pack_inventory()

        initial_inventory = client.portal.call(setup_initial)
        ws.send_text(
            encode(
                "register",
                {
                    "v_min": 1,
                    "v_max": 1,
                    "node_name": cfg.node_name,
                    "environment_checks": True,
                    "packs": [p.model_dump(mode="json") for p in initial_inventory],
                    "envs": {},
                    "pack_dirs": [str(p) for p in cfg.pack_scan_dirs],
                },
            )
        )
        env, reg_ok = decode(ws.receive_text())
        assert env.kind == "register_ok"
        node_id = reg_ok.node_id

        initial_catalog = client.get("/api/pack-catalog", params={"key": "demo/probe@1.0.0"}).json()
        assert len(initial_catalog) == 1
        old_hash = initial_catalog[0]["manifest_hash"]
        old_env = initial_catalog[0]["environment_by_node"][node_id]
        assert old_env["status"] == "satisfied"
        assert old_env["note"] == "v1"

        # Drive the real _pack_watch_loop on the gateway portal loop, forwarding
        # node frames directly through the live TestClient WebSocket.
        def send_over_ws(kind: str, payload):
            ws.send_text(encode(kind, payload))

        async def runtime_send(kind: str, payload):
            await asyncio.to_thread(send_over_ws, kind, payload)

        runtime._ws = object()
        runtime._ws_ready.set()
        runtime._send = runtime_send
        runtime._safe_send = runtime_send

        async def run_edit_and_watch():
            watch_task = asyncio.create_task(runtime._pack_watch_loop())
            try:
                # Wait until native EMFILE triggers fallback to polling mode.
                for _ in range(100):
                    if runtime._pack_watch_mode == "polling":
                        break
                    await asyncio.sleep(0.05)
                assert runtime._pack_watch_mode == "polling"

                # Edit manifest on disk while in polling mode.
                _touch_advance(
                    manifest,
                    manifest.read_text().replace("description: v1", "description: v2"),
                )

                # Wait for automatic reload + catalog consistency.
                for _ in range(120):
                    pack = runtime._packs.get(("demo/probe", "1.0.0"))
                    if pack is not None and pack.manifest_hash != old_hash:
                        rows = app.state.registry.catalog_json(keys={("demo/probe", "1.0.0")})
                        if (
                            rows
                            and rows[0]["manifest_hash"] == pack.manifest_hash
                            and rows[0]["environment_by_node"].get(node_id, {}).get("note") == "v2"
                        ):
                            return pack
                    await asyncio.sleep(0.05)
                raise AssertionError("pack watcher in polling mode did not update catalog in time")
            finally:
                watch_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watch_task

        updated_pack = client.portal.call(run_edit_and_watch)
        assert updated_pack.manifest_hash != old_hash

        # Verify HTTP /api/pack-catalog matches the updated node inventory.
        updated_catalog = client.get("/api/pack-catalog", params={"key": "demo/probe@1.0.0"}).json()
        assert len(updated_catalog) == 1
        assert updated_catalog[0]["manifest_hash"] == updated_pack.manifest_hash
        assert updated_catalog[0]["environment_by_node"][node_id]["status"] == "satisfied"
        assert updated_catalog[0]["environment_by_node"][node_id]["note"] == "v2"

        # Now run a live capability check through /api/capabilities/check and verify
        # node _capability_reply succeeds with no "package inventory changed" error.
        with ThreadPoolExecutor() as pool:
            pending = pool.submit(
                lambda: client.post(
                    "/api/capabilities/check",
                    json={
                        "fresh": True,
                        "graph": {
                            "nodes": [
                                {
                                    "id": "n1",
                                    "kind": "algorithm",
                                    "algorithm_name": "demo/probe",
                                    "algorithm_version": "1.0.0",
                                    "assigned_node_id": node_id,
                                }
                            ],
                            "edges": [],
                        },
                    },
                ).json()["nodes"]["n1"]
            )
            req_env, req_payload = decode(ws.receive_text())
            assert req_env.kind == "capability_req"
            client.portal.call(runtime._capability_reply, req_payload)
            cap_report = pending.result(timeout=10)
            assert cap_report["status"] == "satisfied"
            assert cap_report["note"] == "v2"


@pytest.mark.asyncio
async def test_capability_drift_and_missing_manifest_self_heal_via_background_reload(
    tmp_path: Path,
):
    packs_root = tmp_path / "packs"
    install_root = tmp_path / "installed"
    manifest = _write_declared_manifest(packs_root / "drift@1.0.0", "demo/drift", "1.0.0", "v1")
    cfg = NodeConfig(pack_dirs=[packs_root], installed_packs=install_root)
    runtime = NodeRuntime(cfg, config_path=tmp_path / "config.yaml")
    runtime._packs = _load_packs(cfg.pack_scan_dirs)
    runtime._ws = object()
    runtime._ws_ready.set()

    sent: list[tuple[str, object]] = []

    async def capture_send(kind: str, payload):
        sent.append((kind, payload))

    runtime._send = capture_send
    runtime._safe_send = capture_send
    runtime._environment_report = AsyncMock(
        return_value={"status": "satisfied", "issues": [], "environment_covered": True}
    )

    # Edit manifest without a watcher running: capability check must report drift
    # AND schedule a background pack reload so the retry immediately succeeds.
    manifest.write_text(manifest.read_text().replace("description: v1", "description: v2"))
    await runtime._capability_reply(
        CapabilityReq(req_id="cap-1", algorithm_name="demo/drift", algorithm_version="1.0.0")
    )
    first_resp = next(p for k, p in sent if k == "capability_resp" and p.req_id == "cap-1")
    assert first_resp.error == "package inventory changed; retry environment check"

    assert runtime._background_reload_task is not None
    await asyncio.wait_for(runtime._background_reload_task, timeout=5)
    assert any(k == "packs_updated" for k, _ in sent)
    assert runtime._packs[("demo/drift", "1.0.0")].manifest.description == "v2"

    # Retry now succeeds cleanly.
    await runtime._capability_reply(
        CapabilityReq(req_id="cap-2", algorithm_name="demo/drift", algorithm_version="1.0.0")
    )
    second_resp = next(p for k, p in sent if k == "capability_resp" and p.req_id == "cap-2")
    assert second_resp.error is None
    assert second_resp.report["status"] == "satisfied"
    assert second_resp.environment_inventory_id == (
        runtime._packs[("demo/drift", "1.0.0")].environment_inventory_id
    )

    # Delete manifest on disk: capability check triggers background reload and evicts it.
    manifest.unlink()
    await runtime._capability_reply(
        CapabilityReq(req_id="cap-3", algorithm_name="demo/drift", algorithm_version="1.0.0")
    )
    third_resp = next(p for k, p in sent if k == "capability_resp" and p.req_id == "cap-3")
    assert third_resp.error == "package inventory changed; retry environment check"
    assert runtime._background_reload_task is not None
    await asyncio.wait_for(runtime._background_reload_task, timeout=5)
    assert ("demo/drift", "1.0.0") not in runtime._packs


@pytest.mark.asyncio
async def test_reload_packs_preserves_sync_pending_across_disconnect(tmp_path: Path):
    packs_root = tmp_path / "packs"
    install_root = tmp_path / "installed"
    manifest = _write_declared_manifest(packs_root / "sync@1.0.0", "demo/sync", "1.0.0", "v1")
    cfg = NodeConfig(pack_dirs=[packs_root], installed_packs=install_root)
    runtime = NodeRuntime(cfg, config_path=tmp_path / "config.yaml")
    runtime._packs = _load_packs(cfg.pack_scan_dirs)
    runtime._refresh_environment_evidence = AsyncMock()

    # Edit manifest while gateway is disconnected: _reload_packs fails _send,
    # updates local _packs, and keeps _packs_sync_pending=True.
    manifest.write_text(manifest.read_text().replace("description: v1", "description: v2"))
    with pytest.raises(RuntimeError, match="no gateway connection"):
        await runtime._reload_packs()
    assert runtime._packs[("demo/sync", "1.0.0")].manifest.description == "v2"
    assert runtime._packs_sync_pending is True

    # Once connection returns, _reconcile_packs_after_recovery(only_if_changed=True)
    # must STILL publish packs_updated and refresh environment evidence.
    sent = []

    async def ok_send(kind: str, payload):
        sent.append((kind, payload))

    runtime._send = ok_send
    await runtime._reconcile_packs_after_recovery()
    assert runtime._packs_sync_pending is False
    assert [k for k, _ in sent] == ["packs_updated"]
    runtime._refresh_environment_evidence.assert_awaited_once_with(send_update=True)


@pytest.mark.asyncio
async def test_environment_recheck_survives_missing_manifest_and_heals(tmp_path: Path):
    packs_root = tmp_path / "packs"
    install_root = tmp_path / "installed"
    gone = _write_declared_manifest(packs_root / "gone@1.0.0", "demo/gone", "1.0.0", "v1")
    _write_declared_manifest(packs_root / "keep@1.0.0", "demo/keep", "1.0.0", "v1")
    cfg = NodeConfig(pack_dirs=[packs_root], installed_packs=install_root)
    runtime = NodeRuntime(cfg, config_path=tmp_path / "config.yaml")
    runtime._packs = _load_packs(cfg.pack_scan_dirs)
    runtime._ws = object()
    runtime._ws_ready.set()
    sent = []

    async def capture_send(kind: str, payload):
        sent.append((kind, payload))

    runtime._send = capture_send
    runtime._safe_send = capture_send
    runtime._environment_report = AsyncMock(
        return_value={"status": "satisfied", "issues": [], "environment_covered": True}
    )

    gone.unlink()
    await runtime._refresh_environment_evidence(send_update=True)
    assert ("demo/keep", "1.0.0") in runtime._environment_evidence
    assert runtime._background_reload_task is not None
    await asyncio.wait_for(runtime._background_reload_task, timeout=5)
    assert ("demo/gone", "1.0.0") not in runtime._packs
    assert any(k == "packs_updated" for k, _ in sent)


@pytest.mark.asyncio
async def test_manual_pack_reload_schedules_environment_evidence_refresh(tmp_path: Path):
    packs_root = tmp_path / "packs"
    install_root = tmp_path / "installed"
    config_path = tmp_path / "config.yaml"
    cfg = NodeConfig(pack_dirs=[packs_root], installed_packs=install_root)
    write_node_config(cfg, config_path)
    runtime = NodeRuntime(cfg, config_path=config_path)
    runtime._packs = _load_packs(cfg.pack_scan_dirs)
    runtime._send = AsyncMock()
    runtime._safe_send = AsyncMock()
    refreshed = asyncio.Event()

    async def fake_refresh(*, send_update: bool, fresh: bool = False):
        assert send_update is True
        refreshed.set()

    runtime._refresh_environment_evidence = fake_refresh
    _write_declared_manifest(packs_root / "added@1.0.0", "demo/added", "1.0.0", "v1")

    await runtime._pack_reload_reply(PackReloadReq(req_id="reload-1"))
    await asyncio.wait_for(refreshed.wait(), timeout=5)
    if runtime._env_reload_task is not None:
        await asyncio.wait_for(runtime._env_reload_task, timeout=5)


@pytest.mark.asyncio
async def test_config_watcher_survives_emfile_and_applies_update(tmp_path: Path, monkeypatch):
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    _write_manifest(new_root / "one", "watched", "1.0.0")
    cfg = NodeConfig(pack_dirs=[old_root], installed_packs=tmp_path / "installed")
    config_path = tmp_path / "config.yaml"
    write_node_config(cfg, config_path)

    def emfile_native_awatch(*roots, **kwargs):
        if not kwargs.get("force_polling"):

            async def _fail():
                raise _FakeWatchfilesRustError(
                    "Error creating recommended watcher: Too many open files (os error 24)"
                )
                yield set()  # pragma: no cover

            return _fail()
        kwargs["poll_delay_ms"] = 100
        kwargs["rust_timeout"] = 200
        return real_watchfiles.awatch(*roots, **kwargs)

    monkeypatch.setitem(
        sys.modules, "watchfiles", types.SimpleNamespace(awatch=emfile_native_awatch)
    )

    runtime = NodeRuntime(cfg, config_path=config_path)
    runtime._restart_file_server = AsyncMock()
    runtime._refresh_environment_evidence = AsyncMock()
    runtime._send = AsyncMock()
    runtime._safe_send = AsyncMock()
    runtime._packs = _load_packs(cfg.pack_scan_dirs)

    watcher = asyncio.create_task(runtime._config_watch_loop())
    try:
        for _ in range(100):
            if runtime._config_watch_mode == "polling":
                break
            await asyncio.sleep(0.05)
        assert runtime._config_watch_mode == "polling"

        write_node_config(cfg.model_copy(update={"pack_dirs": [new_root]}), config_path)
        now = config_path.stat().st_mtime + 2
        os.utime(config_path, (now, now))

        for _ in range(100):
            if ("watched", "1.0.0") in runtime._packs:
                break
            await asyncio.sleep(0.05)
        assert ("watched", "1.0.0") in runtime._packs
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher
        if runtime._watch_task is not None:
            runtime._watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await runtime._watch_task


def test_fileserver_pack_asset_watcher_survives_emfile(tmp_path: Path, monkeypatch):
    packs_root = tmp_path / "packs"
    packs_root.mkdir()

    def emfile_native_awatch(*roots, **kwargs):
        if not kwargs.get("force_polling"):

            async def _fail():
                raise _FakeWatchfilesRustError(
                    "Error creating recommended watcher: Too many open files (os error 24)"
                )
                yield set()  # pragma: no cover

            return _fail()
        kwargs["poll_delay_ms"] = 100
        kwargs["rust_timeout"] = 200
        return real_watchfiles.awatch(*roots, **kwargs)

    monkeypatch.setitem(
        sys.modules, "watchfiles", types.SimpleNamespace(awatch=emfile_native_awatch)
    )

    with TestClient(
        create_fileserver_app(workspace_root=tmp_path, pack_dirs=[packs_root])
    ) as client:
        assert client.get("/_pack/live/1.0.0/viewer.js").status_code == 404
        pack_dir = packs_root / "live@1.0.0"
        _write_manifest(pack_dir, "live", "1.0.0")
        (pack_dir / "viewer.js").write_text("console.log('ok')")

        for _ in range(80):
            resp = client.get("/_pack/live/1.0.0/viewer.js")
            if resp.status_code == 200:
                assert resp.text == "console.log('ok')"
                return
            import time

            time.sleep(0.05)
        raise AssertionError("fileserver pack asset watcher did not pick up new pack under EMFILE")


@pytest.mark.asyncio
async def test_workflow_files_watcher_survives_emfile_and_reconciles(tmp_path: Path, monkeypatch):
    root = tmp_path / "workflows"
    root.mkdir()
    wf_path = root / "sample.workflow"
    write_document(wf_path, WorkflowDocument(id="wf-1", name="first", graph=WorkflowGraph()))

    def emfile_native_awatch(*roots, **kwargs):
        if not kwargs.get("force_polling"):

            async def _fail():
                raise _FakeWatchfilesRustError(
                    "Error creating recommended watcher: Too many open files (os error 24)"
                )
                yield set()  # pragma: no cover

            return _fail()
        kwargs["poll_delay_ms"] = 100
        kwargs["rust_timeout"] = 200
        return real_watchfiles.awatch(*roots, **kwargs)

    monkeypatch.setitem(
        sys.modules, "watchfiles", types.SimpleNamespace(awatch=emfile_native_awatch)
    )

    db = await open_database(tmp_path / "db.sqlite")
    try:
        store = WorkflowStore(db)
        files = WorkflowFiles(store, root)
        store.workflow_files = files
        await files.scan()
        assert files.documents["wf-1"].name == "first"

        watch_task = asyncio.create_task(files.watch())
        try:
            await asyncio.sleep(0.2)
            write_document(
                wf_path, WorkflowDocument(id="wf-1", name="second", graph=WorkflowGraph())
            )
            now = wf_path.stat().st_mtime + 2
            os.utime(wf_path, (now, now))
            for _ in range(100):
                if files.documents.get("wf-1") and files.documents["wf-1"].name == "second":
                    return
                await asyncio.sleep(0.05)
            raise AssertionError("workflow watcher did not reconcile edit under EMFILE")
        finally:
            files.stop_event.set()
            watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watch_task
    finally:
        await db.close()
