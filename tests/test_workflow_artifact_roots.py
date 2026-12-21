"""Tests for gateway-local per-workflow artifact storage roots."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from hololab.gateway.app import create_app
from hololab.gateway.artifact_roots import (
    ArtifactRootConflict,
    ArtifactRootPatch,
    ArtifactRootStore,
    resolve_job_workspace_root,
)
from hololab.gateway.proxy import strip_workspace_prefix
from hololab.gateway.registry import NodeSession
from hololab.node.config import NodeConfig, load_node_config, write_node_config
from hololab.node.runtime import NodeRuntime
from hololab.paths import artifact_roots_overlap, validate_artifact_root_path
from hololab.persistence.db import Database
from hololab.protocol.messages import (
    ArtifactDeleteReq,
    GpuInfo,
    JobAssign,
    NodeConfigSetReq,
)


def _session(
    *,
    node_id: str = "node-a",
    workspace_root: str = "/data/ssd2/hololab",
    legacy: list[str] | None = None,
    job_workspace_root: bool = True,
) -> NodeSession:
    return NodeSession(
        node_id=node_id,
        session_id=f"sess-{node_id}",
        node_name=node_id,
        ws=MagicMock(),
        advertised_url=None,
        gpu=GpuInfo(),
        packs=[],
        protocol_v=1,
        workspace_root=workspace_root,
        legacy_workspace_roots=list(legacy or []),
        job_workspace_root=job_workspace_root,
    )


def test_validate_artifact_root_path_and_overlap() -> None:
    assert validate_artifact_root_path("/cloud/cloud-ssd3/large-cam-array/") == (
        "/cloud/cloud-ssd3/large-cam-array"
    )
    for bad in [
        "",
        "   ",
        "relative/path",
        "/cloud/cloud-ssd3/../etc",
        "/cloud/bad\x00path",
        "/",
        "/etc",
        "/etc/hololab",
        "/proc/1",
        "/root",
        "/usr/local",
    ]:
        with pytest.raises(ValueError):
            validate_artifact_root_path(bad)

    assert artifact_roots_overlap("/a/b", "/a/b/c")
    assert artifact_roots_overlap("/a/b/c", "/a/b")
    assert not artifact_roots_overlap("/a/b", "/a/b")
    assert not artifact_roots_overlap("/a/b", "/a/b2")


@pytest.mark.asyncio
async def test_store_persistence_and_optimistic_concurrency(tmp_path: Path) -> None:
    db_path = tmp_path / "gateway.sqlite"
    db = Database(db_path)
    await db.open()
    try:
        now = time.time()

        async def seed(conn):
            await conn.execute(
                "INSERT INTO workflows VALUES (?,?,?,?,?)",
                ("wf-1", "heavy", '{"nodes":[],"edges":[]}', now, now),
            )

        await db.write(seed)
        store = ArtifactRootStore(db)
        initial = await store.get("wf-1")
        assert initial == {"workflow_id": "wf-1", "revision": 0, "roots": {}}

        updated = await store.patch(
            "wf-1",
            ArtifactRootPatch(
                base_revision=0,
                roots={"node-a": "/cloud/cloud-ssd3/wf1/", "node-b": "/mnt/nvme/wf1"},
            ),
        )
        assert updated["revision"] == 1
        assert updated["roots"] == {
            "node-a": "/cloud/cloud-ssd3/wf1",
            "node-b": "/mnt/nvme/wf1",
        }

        with pytest.raises(ArtifactRootConflict) as exc_info:
            await store.patch(
                "wf-1",
                ArtifactRootPatch(base_revision=0, roots={"node-a": None}),
            )
        assert exc_info.value.current["revision"] == 1

        cleared = await store.patch(
            "wf-1",
            ArtifactRootPatch(base_revision=1, roots={"node-a": None}),
        )
        assert cleared["revision"] == 2
        assert cleared["roots"] == {"node-b": "/mnt/nvme/wf1"}
    finally:
        await db.close()

    # Reopen DB to verify restart persistence.
    db2 = Database(db_path)
    await db2.open()
    try:
        store2 = ArtifactRootStore(db2)
        reloaded = await store2.get("wf-1")
        assert reloaded == {
            "workflow_id": "wf-1",
            "revision": 2,
            "roots": {"node-b": "/mnt/nvme/wf1"},
        }
        # Confirm recipe draft_json was never modified.
        async with db2.read() as conn:
            row = await conn.execute_fetchall(
                "SELECT draft_json FROM workflows WHERE workflow_id=?", ("wf-1",)
            )
        assert row[0][0] == '{"nodes":[],"edges":[]}'
    finally:
        await db2.close()


@pytest.mark.asyncio
async def test_resolve_job_workspace_root_multi_node_and_legacy_guard(tmp_path: Path) -> None:
    db = Database(tmp_path / "gateway.sqlite")
    await db.open()
    try:
        now = time.time()

        async def seed(conn):
            await conn.execute(
                "INSERT INTO workflows VALUES (?,?,?,?,?)",
                ("wf-1", "heavy", '{"nodes":[],"edges":[]}', now, now),
            )

        await db.write(seed)
        store = ArtifactRootStore(db)
        await store.patch(
            "wf-1",
            ArtifactRootPatch(base_revision=0, roots={"node-a": "/cloud/cloud-ssd3/wf1"}),
        )

        # Unconfigured node-b falls back to its own default even if legacy.
        sess_b = _session(node_id="node-b", workspace_root="/mnt/b/ws", job_workspace_root=False)
        assert await resolve_job_workspace_root(db, "wf-1", sess_b) == ("/mnt/b/ws", None)

        # Legacy node-a with an override configured fails explicitly rather than silently writing wrong disk.
        sess_a_legacy = _session(
            node_id="node-a",
            workspace_root="/data/ssd2/hololab",
            legacy=["/cloud/cloud-ssd3/wf1"],
            job_workspace_root=False,
        )
        with pytest.raises(ValueError, match="does not support"):
            await resolve_job_workspace_root(db, "wf-1", sess_a_legacy)

        # Node-a without the root authorized fails explicitly.
        sess_a_unauth = _session(node_id="node-a", workspace_root="/data/ssd2/hololab", legacy=[])
        with pytest.raises(ValueError, match="not authorized"):
            await resolve_job_workspace_root(db, "wf-1", sess_a_unauth)

        # Authorized node-a resolves to the configured root.
        sess_a_ok = _session(
            node_id="node-a",
            workspace_root="/data/ssd2/hololab",
            legacy=["/cloud/cloud-ssd3/wf1"],
        )
        assert await resolve_job_workspace_root(db, "wf-1", sess_a_ok) == (
            "/cloud/cloud-ssd3/wf1",
            "/cloud/cloud-ssd3/wf1",
        )
    finally:
        await db.close()


def test_http_api_authorizes_node_root_and_preserves_recipe(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "gw.sqlite")
    with TestClient(app) as client:
        wf = client.post(
            "/api/workflows",
            json={"name": "large cam", "graph": {"nodes": [], "edges": []}},
        ).json()
        wid = wf["workflow_id"]

        # GET starts empty.
        r = client.get(f"/api/workflows/{wid}/artifact-roots")
        assert r.status_code == 200
        assert r.json() == {"workflow_id": wid, "revision": 0, "roots": {}}

        # Offline node -> 409.
        r = client.patch(
            f"/api/workflows/{wid}/artifact-roots",
            json={"base_revision": 0, "roots": {"node-off": "/cloud/cloud-ssd3/heavy"}},
        )
        assert r.status_code == 409

        # Connect a mock node supporting job_workspace_root and intercept config set.
        ws_mock = MagicMock()
        target_dir = str(tmp_path / "ssd3-heavy")
        default_dir = str(tmp_path / "ssd2-default")
        sess = _session(
            node_id="node-a",
            workspace_root=default_dir,
            legacy=[],
            job_workspace_root=True,
        )
        sess.ws = ws_mock
        app.state.registry._sessions["node-a"] = sess

        async def fake_send(text: str) -> None:
            env = json.loads(text)
            if env["kind"] == "node_config_set_req":
                req_id = env["payload"]["req_id"]
                patch = env["payload"]["patch"]
                assert patch == {"register_artifact_root": target_dir}
                fut = app.state.pending_config_replies.get(req_id)
                if fut and not fut.done():
                    fut.set_result(
                        {
                            "ok": True,
                            "config": {
                                "workspace_root": default_dir,
                                "legacy_workspace_roots": [target_dir],
                            },
                        }
                    )

        ws_mock.send_text = AsyncMock(side_effect=fake_send)

        # Overlapping path with default_dir -> 422.
        r = client.patch(
            f"/api/workflows/{wid}/artifact-roots",
            json={"base_revision": 0, "roots": {"node-a": f"{default_dir}/nested"}},
        )
        assert r.status_code == 422

        # Valid path -> 200 and session.legacy_workspace_roots updated.
        r = client.patch(
            f"/api/workflows/{wid}/artifact-roots",
            json={"base_revision": 0, "roots": {"node-a": target_dir}},
        )
        assert r.status_code == 200
        assert r.json() == {
            "workflow_id": wid,
            "revision": 1,
            "roots": {"node-a": target_dir},
        }
        assert sess.legacy_workspace_roots == [target_dir]

        # Clearing succeeds even when node goes offline, and preserves legacy_workspace_roots.
        del app.state.registry._sessions["node-a"]
        r = client.patch(
            f"/api/workflows/{wid}/artifact-roots",
            json={"base_revision": 1, "roots": {"node-a": None}},
        )
        assert r.status_code == 200
        assert r.json() == {"workflow_id": wid, "revision": 2, "roots": {}}

        # Workflow recipe remains completely clean.
        draft = client.get(f"/api/workflows/{wid}").json()
        assert "artifact_roots" not in draft
        assert "artifact_roots" not in draft["graph"]


@pytest.mark.asyncio
async def test_node_runtime_register_whitelist_symlink_and_delete_guard(tmp_path: Path) -> None:
    primary = tmp_path / "ssd2"
    primary.mkdir()
    custom = tmp_path / "ssd3-heavy"
    symlink_root = tmp_path / "link-root"
    symlink_root.symlink_to(primary)
    file_root = tmp_path / "regular-file"
    file_root.write_text("not a dir")

    cfg_path = tmp_path / "node-config.yaml"
    cfg = NodeConfig(
        node_name="kiri-test",
        workspace_root=primary,
        legacy_workspace_roots=[],
    )
    write_node_config(cfg, cfg_path)

    runtime = NodeRuntime(cfg, config_path=cfg_path)
    sent: list[tuple[str, object]] = []

    async def fake_send(kind: str, payload: object) -> None:
        sent.append((kind, payload))

    runtime._send = fake_send  # type: ignore[method-assign]
    runtime._restart_file_server = AsyncMock()  # type: ignore[method-assign]

    # Reject symlink target.
    await runtime._handle_config_set_req(
        NodeConfigSetReq(req_id="r1", patch={"register_artifact_root": str(symlink_root)})
    )
    assert sent[-1][1].ok is False
    assert "symlink" in (sent[-1][1].error or "").lower()

    # Reject regular file target.
    await runtime._handle_config_set_req(
        NodeConfigSetReq(req_id="r2", patch={"register_artifact_root": str(file_root)})
    )
    assert sent[-1][1].ok is False

    # Reject nested child of primary.
    await runtime._handle_config_set_req(
        NodeConfigSetReq(req_id="r3", patch={"register_artifact_root": str(primary / "nested")})
    )
    assert sent[-1][1].ok is False
    assert "overlap" in (sent[-1][1].error or "").lower()

    # Accept valid disjoint directory: creates dir, persists config.yaml, restarts file server.
    await runtime._handle_config_set_req(
        NodeConfigSetReq(req_id="r4", patch={"register_artifact_root": str(custom)})
    )
    assert sent[-1][1].ok is True
    assert custom.is_dir()
    reloaded = load_node_config(cfg_path)
    assert custom in reloaded.legacy_workspace_roots
    assert runtime._restart_file_server.await_count == 1

    # JobAssign whitelist: authorized custom root passes; unauthorized path fails.
    ok_assign = JobAssign(
        job_id="j1",
        workflow_id="wf-1",
        algorithm_name="demo/pack",
        algorithm_version="0.1.0",
        workspace_root=str(custom),
    )
    assert runtime._resolve_job_workspace_root(ok_assign) == custom

    bad_assign = JobAssign(
        job_id="j2",
        workflow_id="wf-1",
        algorithm_name="demo/pack",
        algorithm_version="0.1.0",
        workspace_root=str(tmp_path / "unregistered"),
    )
    with pytest.raises(ValueError, match="not an authorized workspace root"):
        runtime._resolve_job_workspace_root(bad_assign)

    # Shard prefix containment guard.
    bad_shard = JobAssign(
        job_id="j3",
        workflow_id="wf-1",
        algorithm_name="demo/pack",
        algorithm_version="0.1.0",
        workspace_root=str(custom),
        shard_element_id="e0",
        shard_output_prefix=str(primary / "w" / "wf-1" / "j" / "parent"),
    )
    with pytest.raises(ValueError, match="outside authorized workflow root"):
        runtime._resolve_job_workspace_root(bad_shard)

    good_shard = JobAssign(
        job_id="j4",
        workflow_id="wf-1",
        algorithm_name="demo/pack",
        algorithm_version="0.1.0",
        workspace_root=str(custom),
        shard_element_id="e0",
        shard_output_prefix=str(custom / "w" / "wf-1" / "j" / "parent"),
    )
    assert runtime._resolve_job_workspace_root(good_shard) == custom

    # Delete guard: allows artifact inside custom root, refuses deleting custom root itself.
    artifact_dir = custom / "w" / "wf-1" / "j" / "j1" / "out"
    artifact_dir.mkdir(parents=True)
    (artifact_dir / "data.bin").write_bytes(b"hello")
    assert runtime._path_is_under_workspace(artifact_dir) is True
    assert runtime._path_is_under_workspace(custom) is False

    await runtime._handle_artifact_delete_req(
        ArtifactDeleteReq(req_id="d1", handle_id="h-root", path=str(custom))
    )
    assert sent[-1][1].ok is False
    assert custom.exists()

    await runtime._handle_artifact_delete_req(
        ArtifactDeleteReq(req_id="d2", handle_id="h-art", path=str(artifact_dir))
    )
    assert sent[-1][1].ok is True
    assert not artifact_dir.exists()

    # Symlink handle inside custom root pointing to an external file: unlinks link only, preserves external target.
    ext_input = tmp_path / "external-input.png"
    ext_input.write_bytes(b"source-bytes")
    sym_parent = custom / "w" / "wf-1" / "j" / "j2"
    sym_parent.mkdir(parents=True)
    sym_handle = sym_parent / "image"
    sym_handle.symlink_to(ext_input)
    await runtime._handle_artifact_delete_req(
        ArtifactDeleteReq(req_id="d3", handle_id="h-sym", path=str(sym_handle))
    )
    assert sent[-1][1].ok is True
    assert not sym_handle.is_symlink()
    assert ext_input.read_bytes() == b"source-bytes"

    # Scratch sweeper cleans stale scratch under custom root too.
    stale_scratch = custom / "scratch" / "old-job"
    stale_scratch.mkdir(parents=True)
    (stale_scratch / "tmp.txt").write_text("stale")
    old_ts = time.time() - 80 * 3600
    os.utime(stale_scratch, (old_ts, old_ts))
    runtime._sweep_scratch_once()
    assert not stale_scratch.exists()


def test_strip_workspace_prefix_longest_match() -> None:
    s = _session(
        workspace_root="/cloud/cloud-ssd2/hololab",
        legacy=["/cloud/cloud-ssd3/large-cam-array", "/cloud/cloud-ssd3"],
    )
    assert (
        strip_workspace_prefix(s, "/cloud/cloud-ssd3/large-cam-array/w/wf/j/job/out/file.png")
        == "w/wf/j/job/out/file.png"
    )


@pytest.mark.asyncio
async def test_e2e_real_node_dispatch_writes_to_workflow_artifact_root_and_clears_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: real gateway + real NodeRuntime + real pack subprocess.

    Verifies:
      1. Workflow A configured with custom root writes output + scratch + fanout shards into custom root.
      2. Workflow B without override still writes into node default workspace_root.
      3. Proxy fetch and handle lookup succeed for both roots.
      4. Clearing Workflow A's override routes future jobs back to default while
         keeping historical artifacts in custom root readable and deletable.
    """
    import socket
    import sys

    import httpx
    import uvicorn

    from hololab.node.runtime import NodeRuntime

    monkeypatch.setenv("HOLOLAB_HOME", str(tmp_path / "holo-home"))
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "1")
    for var in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)

    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    pack_dir = tmp_path / "packs" / "echo-text@0.1.0"
    pack_dir.mkdir(parents=True)
    (pack_dir / "manifest.yaml").write_text(
        f"""apiVersion: hololab.dev/v1
kind: Algorithm
name: test/echo-text
version: 0.1.0
runtime:
  env: py
outputs:
  result:
    tags: [text]
    storage: dir
params:
  label:
    type: string
    default: hello
exec:
  shell: |
    {sys.executable} -c "from pathlib import Path; Path('{{{{ outputs.result }}}}').mkdir(parents=True, exist_ok=True); (Path('{{{{ outputs.result }}}}') / 'msg.txt').write_text('{{{{ params.label }}}}'); (Path('{{{{ scratch_dir }}}}') / 'work.tmp').write_text('ok')"
"""
    )

    fanout_src_dir = tmp_path / "packs" / "make-arr@0.1.0"
    fanout_src_dir.mkdir(parents=True)
    (fanout_src_dir / "run.py").write_text(
        """import sys
from pathlib import Path
out = Path(sys.argv[1])
for i, val in enumerate(("a", "b")):
    d = out / f"p_{i:016d}"
    d.mkdir(parents=True, exist_ok=True)
    (d / "v.txt").write_text(val)
"""
    )
    (fanout_src_dir / "manifest.yaml").write_text(
        f"""apiVersion: hololab.dev/v1
kind: Algorithm
name: test/make-arr
version: 0.1.0
runtime:
  env: py
outputs:
  entries:
    tags: [directory]
    storage: dir
    arrayed: true
exec:
  shell: |
    {sys.executable} {fanout_src_dir / "run.py"} {{{{ outputs.entries }}}}
"""
    )

    fanout_map_dir = tmp_path / "packs" / "map-item@0.1.0"
    fanout_map_dir.mkdir(parents=True)
    (fanout_map_dir / "run.py").write_text(
        """import sys
from pathlib import Path
inp = (Path(sys.argv[1]) / "v.txt").read_text()
out = Path(sys.argv[2])
out.mkdir(parents=True, exist_ok=True)
(out / "v.txt").write_text("mapped:" + inp)
"""
    )
    (fanout_map_dir / "manifest.yaml").write_text(
        f"""apiVersion: hololab.dev/v1
kind: Algorithm
name: test/map-item
version: 0.1.0
runtime:
  env: py
arrayable: true
inputs:
  item:
    tags: [directory]
    storage: dir
outputs:
  mapped:
    tags: [directory]
    storage: dir
exec:
  shell: |
    {sys.executable} {fanout_map_dir / "run.py"} {{{{ inputs.item }}}} {{{{ outputs.mapped }}}}
"""
    )

    default_ws = tmp_path / "default-ws"
    default_ws.mkdir()
    custom_ws = tmp_path / "ssd3-custom"
    gw_port = _free_port()
    fs_port = _free_port()

    app = create_app(db_path=tmp_path / "gw.sqlite")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=gw_port, log_level="error"))
    gw_task = asyncio.create_task(server.serve())

    cfg_path = tmp_path / "node-config.yaml"
    cfg = NodeConfig(
        node_name="e2e-node",
        gateway_url=f"ws://127.0.0.1:{gw_port}",
        file_server_host="127.0.0.1",
        file_server_port=fs_port,
        workspace_root=default_ws,
        pack_dirs=[pack_dir.parent],
        installed_packs=tmp_path / "installed_packs",
        envs={"py": sys.prefix},
        use_env_cache=False,
    )
    write_node_config(cfg, cfg_path)
    runtime = NodeRuntime(cfg, config_path=cfg_path)
    node_task = asyncio.create_task(runtime.run())

    base = f"http://127.0.0.1:{gw_port}"
    try:
        async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
            node_id = None
            for _ in range(150):
                try:
                    r = await client.get(f"{base}/api/nodes")
                    if r.status_code == 200 and r.json():
                        n = r.json()[0]
                        if any(p["name"] == "test/echo-text" for p in (n.get("packs") or [])):
                            node_id = n["node_id"]
                            assert n.get("job_workspace_root") is True
                            break
                except Exception:
                    pass
                await asyncio.sleep(0.1)
            assert node_id is not None

            def _graph(label: str) -> dict:
                return {
                    "nodes": [
                        {
                            "id": "n1",
                            "algorithm_name": "test/echo-text",
                            "algorithm_version": "0.1.0",
                            "assigned_node_id": node_id,
                            "params": {"label": label},
                        }
                    ],
                    "edges": [],
                }

            wf_a = (
                await client.post(
                    f"{base}/api/workflows", json={"name": "heavy-a", "graph": _graph("on-ssd3")}
                )
            ).json()["workflow_id"]
            wf_b = (
                await client.post(
                    f"{base}/api/workflows", json={"name": "normal-b", "graph": _graph("on-ssd2")}
                )
            ).json()["workflow_id"]

            # Configure custom root ONLY for wf_a.
            r = await client.patch(
                f"{base}/api/workflows/{wf_a}/artifact-roots",
                json={"base_revision": 0, "roots": {node_id: str(custom_ws)}},
            )
            assert r.status_code == 200, r.text
            assert custom_ws.is_dir()

            # Run wf_a -> lands under custom_ws.
            run_a = await client.post(f"{base}/api/workflows/{wf_a}/run")
            assert run_a.status_code == 200, run_a.text
            snap_a = run_a.json()["snapshot_id"]
            detail_a = (
                await client.get(f"{base}/api/snapshots/{snap_a}?wait_for_state=done&timeout=30")
            ).json()
            assert detail_a["jobs"][0]["state"] == "done"
            hid_a = detail_a["jobs"][0]["output_handles"]["result"]
            h_a = (await client.get(f"{base}/api/handles/{hid_a}")).json()
            assert h_a["absolute_path"].startswith(str(custom_ws) + f"/w/{wf_a}/j/")
            assert (Path(h_a["absolute_path"]) / "msg.txt").read_text() == "on-ssd3"
            pr = await client.get(f"{base}{h_a['proxy_url']}/msg.txt")
            assert pr.status_code == 200
            assert pr.text == "on-ssd3"

            # Fan-out on custom root: parent aggregate + shard outputs all land under custom_ws.
            fanout_graph = {
                "nodes": [
                    {
                        "id": "src",
                        "algorithm_name": "test/make-arr",
                        "algorithm_version": "0.1.0",
                        "assigned_node_id": node_id,
                    },
                    {
                        "id": "mapper",
                        "algorithm_name": "test/map-item",
                        "algorithm_version": "0.1.0",
                        "assigned_node_id": node_id,
                        "arrayed_toggle": True,
                    },
                ],
                "edges": [
                    {
                        "id": "e1",
                        "source": "src",
                        "sourceHandle": "entries",
                        "target": "mapper",
                        "targetHandle": "item",
                    }
                ],
            }
            wf_fan = (
                await client.post(
                    f"{base}/api/workflows", json={"name": "heavy-fanout", "graph": fanout_graph}
                )
            ).json()["workflow_id"]
            r = await client.patch(
                f"{base}/api/workflows/{wf_fan}/artifact-roots",
                json={"base_revision": 0, "roots": {node_id: str(custom_ws)}},
            )
            assert r.status_code == 200, r.text
            snap_f = (await client.post(f"{base}/api/workflows/{wf_fan}/run")).json()["snapshot_id"]
            detail_f = (
                await client.get(f"{base}/api/snapshots/{snap_f}?wait_for_state=done&timeout=30")
            ).json()
            parent_jobs = [
                j
                for j in detail_f["jobs"]
                if j["graph_node_id"] == "mapper" and j["parent_job_id"] is None
            ]
            assert len(parent_jobs) == 1 and parent_jobs[0]["state"] == "done", [
                (j["graph_node_id"], j["state"], j.get("fail_message")) for j in detail_f["jobs"]
            ]
            agg_hid = parent_jobs[0]["output_handles"]["mapped"]
            agg_h = (await client.get(f"{base}/api/handles/{agg_hid}")).json()
            from hololab.array_positions import encode_position

            p0, p1 = encode_position(0), encode_position(1)
            assert agg_h["absolute_path"].startswith(str(custom_ws) + f"/w/{wf_fan}/j/")
            assert (Path(agg_h["absolute_path"]) / p0 / "v.txt").read_text() == "mapped:a"
            assert (Path(agg_h["absolute_path"]) / p1 / "v.txt").read_text() == "mapped:b"
            pr_f = await client.get(f"{base}{agg_h['proxy_url']}/{p1}/v.txt")
            assert pr_f.status_code == 200
            assert pr_f.text == "mapped:b"

            # Run wf_b -> still lands under default_ws.
            snap_b = (await client.post(f"{base}/api/workflows/{wf_b}/run")).json()["snapshot_id"]
            detail_b = (
                await client.get(f"{base}/api/snapshots/{snap_b}?wait_for_state=done&timeout=30")
            ).json()
            assert detail_b["jobs"][0]["state"] == "done"
            hid_b = detail_b["jobs"][0]["output_handles"]["result"]
            h_b = (await client.get(f"{base}/api/handles/{hid_b}")).json()
            assert h_b["absolute_path"].startswith(str(default_ws) + f"/w/{wf_b}/j/")

            # Clear wf_a's override -> new job goes back to default_ws, old handle stays readable & deletable.
            r = await client.patch(
                f"{base}/api/workflows/{wf_a}/artifact-roots",
                json={"base_revision": 1, "roots": {node_id: None}},
            )
            assert r.status_code == 200
            snap_a2 = (await client.post(f"{base}/api/workflows/{wf_a}/run")).json()["snapshot_id"]
            detail_a2 = (
                await client.get(f"{base}/api/snapshots/{snap_a2}?wait_for_state=done&timeout=30")
            ).json()
            assert detail_a2["jobs"][0]["state"] == "done"
            hid_a2 = detail_a2["jobs"][0]["output_handles"]["result"]
            h_a2 = (await client.get(f"{base}/api/handles/{hid_a2}")).json()
            assert h_a2["absolute_path"].startswith(str(default_ws) + f"/w/{wf_a}/j/")

            # Historical artifact in custom_ws is STILL readable via proxy after clearing preference.
            pr_old = await client.get(f"{base}{h_a['proxy_url']}/msg.txt")
            assert pr_old.status_code == 200
            assert pr_old.text == "on-ssd3"

            # Deleting old snapshot physically deletes the artifact from custom_ws.
            del_r = await client.delete(f"{base}/api/snapshots/{snap_a}")
            assert del_r.status_code == 200, del_r.text
            assert not Path(h_a["absolute_path"]).exists()
    finally:
        node_task.cancel()
        with pytest.raises((asyncio.CancelledError, Exception)):
            await node_task
        server.should_exit = True
        await gw_task
