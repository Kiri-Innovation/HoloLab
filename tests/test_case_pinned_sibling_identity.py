"""Tests for opt-in sibling code-identity pinning on parallel new-version Case runs.

Verifies the minimal extension ``preserve_unrun_sibling_identities`` paired with
``inherit_unrun_identities_from_version_id``:
1. Parallel bumped-version node (e.g. ``0.9.0+``) when the legacy sibling Pack
   version (``0.8.0+``) is retired/removed AND another sibling Pack
   (``ftgspp-init-tracks@0.2.0``) has drifted on disk:
   - Triggering Case executes ONLY the new parallel node and retains all of its
     own untouched sibling/downstream results.
   - Sibling Cases auto-sync and retain 100% of their own completed results with
     zero cross-Case bleed; Cases without those jobs get zero sibling pins.
   - Unexecuted drifted siblings (0 real completed jobs) are NEVER pinned.
   - Re-running any pinned sibling node (retired or drifted) on the pinned
     version fails closed for both single-node and whole-graph batches.
   - Default API (``preserve_unrun_sibling_identities=False``) keeps exact
     backward-compatible semantics.
2. Structural/param/binding/Case-variable/recipe-hash-lock changes invalidate
   sibling pinning cleanly (and propagate downstream).
3. Ref-counted GC protection on deleting old base snapshots + 2nd-hop lineage
   continuity downstream of retired/drifted pinned nodes after origin deletion.
4. Concurrency, CAS (``case_revision`` / ``expected_draft_updated_ts``),
   ``batch_id`` conflict, active sibling skip, and archived-Case exclusion.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi.testclient import TestClient

from hololab.gateway import case_node_run, cases, device_bindings
from hololab.gateway.app import create_app
from hololab.gateway.registry import NodeSession
from hololab.gateway.workflows import VariableDeclaration, WorkflowGraph
from hololab.protocol.messages import GpuInfo, PackInventoryEntry

SRC_SHA = "1" * 64
PI4_V080_SHA = "5" * 64
PI4_V090_SHA = "6" * 64
INIT_OLD_SHA = "a" * 64
INIT_NEW_SHA = "b" * 64
EXPORT_SHA = "7" * 64
CAM_SHA = "8" * 64
RENDER_SHA = "9" * 64


def _catalog(*, include_v080: bool = True, include_v090: bool = False) -> list[dict]:
    items = [
        {
            "name": "k4d/rig-capture-source",
            "version": "0.2.0",
            "manifest_hash": "m-src",
            "inputs": {},
            "outputs": {"capture": {"tags": ["capture"]}},
            "params": {"capture_dir": {"type": "path", "default": ""}},
        },
        {
            "name": "k4d/ftgspp-init-tracks",
            "version": "0.2.0",
            "manifest_hash": "m-init",
            "inputs": {"colmap_4d": {"tags": ["colmap4d"]}},
            "outputs": {"model": {"tags": ["ftgspp-model"]}},
            "params": {},
        },
        {
            "name": "k4d/ftgspp-export-k4d",
            "version": "0.1.0",
            "manifest_hash": "m-exp",
            "inputs": {"state": {"tags": ["ftgspp-model"]}},
            "outputs": {"k4d": {"tags": ["k4d"]}},
            "params": {},
        },
        {
            "name": "k4d/build-camera",
            "version": "0.1.0",
            "manifest_hash": "m-cam",
            "inputs": {},
            "outputs": {"camera": {"tags": ["colmap-single-cam"]}},
            "params": {"fx": {"type": "float", "default": 2770.0}},
        },
        {
            "name": "k4d/k4d-render",
            "version": "0.1.0",
            "manifest_hash": "m-ren",
            "inputs": {
                "model": {"tags": ["k4d"]},
                "camera": {"tags": ["colmap-single-cam"]},
            },
            "outputs": {"video": {"tags": ["video-source"]}},
            "params": {"fps": {"type": "int", "default": 60}},
        },
    ]
    if include_v080:
        items.append(
            {
                "name": "k4d/pi4-segment-track",
                "version": "0.8.0+",
                "manifest_hash": "m-pi4-080",
                "inputs": {"segment": {"tags": ["capture"]}},
                "outputs": {"tracked_segment": {"tags": ["colmap4d"]}},
                "params": {
                    "floor_fix_x": {"type": "float", "default": 45.0},
                    "max_size": {"type": "int", "default": 320},
                },
            }
        )
    if include_v090:
        items.append(
            {
                "name": "k4d/pi4-segment-track",
                "version": "0.9.0+",
                "manifest_hash": "m-pi4-090",
                "inputs": {"segment": {"tags": ["capture"]}},
                "outputs": {"tracked_segment": {"tags": ["colmap4d"]}},
                "params": {
                    "floor_fix_x": {"type": "float", "default": 45.0},
                    "max_size": {"type": "int", "default": 320},
                    "rig_ba_min_views": {"type": "int", "default": 3},
                },
            }
        )
    return items


def _graph(
    *,
    include_parallel_v090: bool = False,
    include_unused_sibling: bool = True,
    include_render_hop2: bool = False,
    pi4_max_size: int = 320,
    recipe_dependencies: list[dict] | None = None,
) -> WorkflowGraph:
    variables = {
        "input_dir": VariableDeclaration(type="path", description="", default="/data/default"),
        "floor_fix_x": VariableDeclaration(type="float", description="", default=45.0),
    }
    nodes: list[dict] = [
        {
            "id": "src",
            "kind": "algorithm",
            "algorithm_name": "k4d/rig-capture-source",
            "algorithm_version": "0.2.0",
            "assigned_node_id": "node-1",
            "params": {"capture_dir": ""},
            "param_bindings": {"capture_dir": "input_dir"},
            "position": {"x": 0, "y": 0},
        },
        {
            "id": "pi4_track",
            "kind": "algorithm",
            "algorithm_name": "k4d/pi4-segment-track",
            "algorithm_version": "0.8.0+",
            "assigned_node_id": "node-1",
            "params": {"floor_fix_x": 45.0, "max_size": pi4_max_size},
            "param_bindings": {"floor_fix_x": "floor_fix_x"},
            "position": {"x": 200, "y": 0},
        },
        {
            "id": "init_tracks",
            "kind": "algorithm",
            "algorithm_name": "k4d/ftgspp-init-tracks",
            "algorithm_version": "0.2.0",
            "assigned_node_id": "node-1",
            "params": {},
            "position": {"x": 400, "y": 0},
        },
        {
            "id": "export_zv",
            "kind": "algorithm",
            "algorithm_name": "k4d/ftgspp-export-k4d",
            "algorithm_version": "0.1.0",
            "assigned_node_id": "node-1",
            "params": {},
            "position": {"x": 600, "y": 0},
        },
        {
            "id": "cam_node",
            "kind": "algorithm",
            "algorithm_name": "k4d/build-camera",
            "algorithm_version": "0.1.0",
            "assigned_node_id": "node-1",
            "params": {"fx": 2770.0},
            "position": {"x": 600, "y": 200},
        },
        {
            "id": "render_zv",
            "kind": "algorithm",
            "algorithm_name": "k4d/k4d-render",
            "algorithm_version": "0.1.0",
            "assigned_node_id": "node-1",
            "params": {"fps": 60},
            "position": {"x": 800, "y": 0},
        },
    ]
    edges: list[dict] = [
        {
            "id": "e1",
            "source": "src",
            "sourceHandle": "capture",
            "target": "pi4_track",
            "targetHandle": "segment",
        },
        {
            "id": "e2",
            "source": "pi4_track",
            "sourceHandle": "tracked_segment",
            "target": "init_tracks",
            "targetHandle": "colmap_4d",
        },
        {
            "id": "e3",
            "source": "init_tracks",
            "sourceHandle": "model",
            "target": "export_zv",
            "targetHandle": "state",
        },
        {
            "id": "e4",
            "source": "export_zv",
            "sourceHandle": "k4d",
            "target": "render_zv",
            "targetHandle": "model",
        },
        {
            "id": "e5",
            "source": "cam_node",
            "sourceHandle": "camera",
            "target": "render_zv",
            "targetHandle": "camera",
        },
    ]
    if include_unused_sibling:
        nodes.append(
            {
                "id": "pi4_track_unused",
                "kind": "algorithm",
                "algorithm_name": "k4d/pi4-segment-track",
                "algorithm_version": "0.8.0+",
                "assigned_node_id": "node-1",
                "params": {"floor_fix_x": 45.0, "max_size": 320},
                "param_bindings": {"floor_fix_x": "floor_fix_x"},
                "position": {"x": 200, "y": 260},
            }
        )
        edges.append(
            {
                "id": "e_unused",
                "source": "src",
                "sourceHandle": "capture",
                "target": "pi4_track_unused",
                "targetHandle": "segment",
            }
        )
    if include_parallel_v090:
        nodes.append(
            {
                "id": "pi4_track_v090",
                "kind": "algorithm",
                "algorithm_name": "k4d/pi4-segment-track",
                "algorithm_version": "0.9.0+",
                "assigned_node_id": "node-1",
                "params": {"floor_fix_x": 45.0, "max_size": 320, "rig_ba_min_views": 3},
                "param_bindings": {"floor_fix_x": "floor_fix_x"},
                "position": {"x": 200, "y": -240},
            }
        )
        edges.append(
            {
                "id": "e_v090",
                "source": "src",
                "sourceHandle": "capture",
                "target": "pi4_track_v090",
                "targetHandle": "segment",
            }
        )
    if include_render_hop2:
        nodes.append(
            {
                "id": "render_hop2",
                "kind": "algorithm",
                "algorithm_name": "k4d/k4d-render",
                "algorithm_version": "0.1.0",
                "assigned_node_id": "node-1",
                "params": {"fps": 30},
                "position": {"x": 800, "y": 200},
            }
        )
        edges.extend(
            [
                {
                    "id": "e_h2_m",
                    "source": "export_zv",
                    "sourceHandle": "k4d",
                    "target": "render_hop2",
                    "targetHandle": "model",
                },
                {
                    "id": "e_h2_c",
                    "source": "cam_node",
                    "sourceHandle": "camera",
                    "target": "render_hop2",
                    "targetHandle": "camera",
                },
            ]
        )
    return WorkflowGraph(
        variables=variables,
        nodes=nodes,
        edges=edges,
        recipe_dependencies=recipe_dependencies or [],
    )


def _install_fake_runtime(
    monkeypatch,
    live_shas: dict[tuple[str, str], str | None],
    executed_runs: list[dict],
):
    port_by_alg = {
        "k4d/rig-capture-source": ("capture", ["capture"]),
        "k4d/pi4-segment-track": ("tracked_segment", ["colmap4d"]),
        "k4d/ftgspp-init-tracks": ("model", ["ftgspp-model"]),
        "k4d/ftgspp-export-k4d": ("k4d", ["k4d"]),
        "k4d/build-camera": ("camera", ["colmap-single-cam"]),
        "k4d/k4d-render": ("video", ["video-source"]),
    }

    def _cur_catalog() -> list[dict]:
        return _catalog(
            include_v080=live_shas.get(("k4d/pi4-segment-track", "0.8.0+")) is not None,
            include_v090=live_shas.get(("k4d/pi4-segment-track", "0.9.0+")) is not None,
        )

    async def fake_route(app, graph, *, required=None, **kwargs):
        routing = {}
        for node in graph.nodes:
            if node.kind == "algorithm":
                key = (node.algorithm_name, node.algorithm_version)
                if live_shas.get(key) is None:
                    if required is None or node.id in required:
                        raise ValueError(f"{node.id}: pack {key[0]}@{key[1]} unavailable")
                    node.assigned_node_id = None
                    routing[node.id] = "unavailable"
                else:
                    node.assigned_node_id = "node-1"
                    routing[node.id] = "bound"
        return {
            "revision": 0,
            "bindings": {},
            "issues": [],
            "reports": {},
            "routing": routing,
        }

    async def fake_catalog(registry, graph):
        return _cur_catalog()

    async def fake_capture(app, graph, *, required=None, preverified=None):
        for node in graph.nodes:
            if node.kind != "algorithm":
                continue
            if required is not None and node.id not in required:
                continue
            key = (node.algorithm_name, node.algorithm_version)
            sha = live_shas.get(key)
            if not sha:
                raise ValueError(f"{node.id}: pack unavailable")
            node.code_identity = {
                "format": "hololab-code-identity/v1",
                "sha256": sha,
                "source": f"{node.algorithm_name}@{node.algorithm_version}",
                "effective_params": dict(node.params or {}),
            }

    async def fake_prepare(app, graph, *, required=None, timing_id=None, **kwargs):
        cat = _cur_catalog()
        out = graph.model_copy(deep=True)
        prepared_nodes = []
        issues = []
        for node in out.nodes:
            if node.kind != "algorithm":
                continue
            key = (node.algorithm_name, node.algorithm_version)
            sha = live_shas.get(key)
            if sha is None:
                issues.append(
                    {"node_id": node.id, "message": f"pack {key[0]}@{key[1]} unavailable"}
                )
                node.code_identity = None
                continue
            if required is None or node.id in required:
                node.code_identity = {
                    "format": "hololab-code-identity/v1",
                    "sha256": sha,
                    "source": f"{node.algorithm_name}@{node.algorithm_version}",
                    "effective_params": dict(node.params or {}),
                }
            else:
                node.code_identity = None
            prepared_nodes.append(node.id)
        out.execution = {
            **(out.execution or {}),
            "version": 1,
            "prepared_nodes": prepared_nodes,
            "issues": issues,
            "packs": cat,
            "variable_values": dict(out.variable_values),
            "resolved_variables": dict(out.variable_values),
        }
        return out

    def fake_validate(registry, graph, *, target_node_id=None):
        return None

    async def fake_run_snapshot(
        app, *, snapshot_id, graph, workflow_id, skip_graph_nodes=None, seed_outputs=None, **kwargs
    ):
        skipped = set(skip_graph_nodes or ())
        targets = [n for n in graph.nodes if n.kind == "algorithm" and n.id not in skipped]
        now = time.time()
        for target in targets:
            jid = str(uuid4())
            hid = str(uuid4())
            port_name, tags = port_by_alg[target.algorithm_name]
            wired_inputs = {}
            for edge in graph.edges:
                if edge.target == target.id:
                    src_ports = (seed_outputs or {}).get(edge.source) or {}
                    if edge.sourceHandle in src_ports:
                        wired_inputs[edge.targetHandle] = src_ports[edge.sourceHandle]
            resolved_params = dict(target.params or {})
            for p, vname in (target.param_bindings or {}).items():
                decl = graph.variables.get(vname)
                resolved_params[p] = (graph.variable_values or {}).get(
                    vname, decl.default if decl is not None else None
                )
            sha = (target.code_identity or {}).get("sha256")

            async def write_job(
                conn,
                jid=jid,
                hid=hid,
                target=target,
                port_name=port_name,
                tags=tags,
                wired_inputs=wired_inputs,
                resolved_params=resolved_params,
                sha=sha,
            ):
                await conn.execute(
                    "INSERT INTO jobs (job_id, workflow_id, snapshot_id, graph_node_id, node_id, "
                    "algorithm_name, algorithm_version, params_json, input_handles_json, state, "
                    "created_ts, updated_ts, started_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        jid,
                        workflow_id,
                        snapshot_id,
                        target.id,
                        "node-1",
                        target.algorithm_name,
                        target.algorithm_version,
                        json.dumps(resolved_params),
                        json.dumps(wired_inputs),
                        "done",
                        now,
                        now,
                        now,
                    ),
                )
                await conn.execute(
                    "INSERT INTO snapshot_jobs (snapshot_id, job_id, graph_node_id) VALUES (?,?,?)",
                    (snapshot_id, jid, target.id),
                )
                await conn.execute(
                    "INSERT INTO handles (handle_id, node_id, kind, tags_json, path, size_bytes, "
                    "job_id, output_port_name, created_ts) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        hid,
                        "node-1",
                        "file" if port_name in ("k4d", "camera") else "dir",
                        json.dumps(tags),
                        f"/ws/w/{workflow_id}/j/{jid}/{port_name}",
                        1024,
                        jid,
                        port_name,
                        now,
                    ),
                )
                if sha:
                    await conn.execute(
                        "INSERT INTO job_code_identities (job_id, record_json) VALUES (?,?)",
                        (jid, json.dumps({"sha256": sha})),
                    )

            await app.state.db.write(write_job)
            executed_runs.append(
                {
                    "snapshot_id": snapshot_id,
                    "node_id": target.id,
                    "alg": f"{target.algorithm_name}@{target.algorithm_version}",
                    "job_id": jid,
                    "handle_id": hid,
                    "inputs": wired_inputs,
                    "sha": sha,
                }
            )

    monkeypatch.setattr(device_bindings, "resolve_devices", fake_route)
    monkeypatch.setattr(cases, "async_catalog_for_graph", fake_catalog)
    monkeypatch.setattr("hololab.gateway.case_fork_sync.async_catalog_for_graph", fake_catalog)
    monkeypatch.setattr(cases, "capture_code_identities", fake_capture)
    monkeypatch.setattr(cases, "prepare_execution", fake_prepare)
    monkeypatch.setattr(case_node_run, "prepare_execution", fake_prepare)
    monkeypatch.setattr(case_node_run, "validate_prepared_graph", fake_validate)
    monkeypatch.setattr(case_node_run, "run_snapshot", fake_run_snapshot)


def _register_fake_node(app, tmp_path, *, live_shas: dict[tuple[str, str], str | None]):
    cat = _catalog(
        include_v080=live_shas.get(("k4d/pi4-segment-track", "0.8.0+")) is not None,
        include_v090=live_shas.get(("k4d/pi4-segment-track", "0.9.0+")) is not None,
    )
    packs = [
        PackInventoryEntry(
            name=p["name"],
            version=p["version"],
            manifest_hash=p["manifest_hash"],
            inputs=p["inputs"],
            outputs=p["outputs"],
            params=p["params"],
        )
        for p in cat
    ]
    ws_root = str(tmp_path / "ws")
    session = NodeSession(
        node_id="node-1",
        session_id="sess-1",
        node_name="Kiri4090-test",
        ws=SimpleNamespace(send_text=AsyncMock()),
        advertised_url=None,
        gpu=GpuInfo(count=1, name="RTX4090", total_vram_gb=24.0),
        packs=packs,
        protocol_v=1,
        workspace_root=ws_root,
    )
    app.state.registry._sessions["node-1"] = session
    return session


def _wait_batch_terminal(
    client: TestClient, wid: str, batch_id: str, timeout_s: float = 10.0
) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        resp = client.get(f"/api/workflows/{wid}/cases/batches/{batch_id}")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        states = [a["state"] for a in data["attempts"]]
        if states and all(s in ("done", "failed", "cancelled") for s in states):
            return data
        time.sleep(0.02)
    raise AssertionError(f"Batch {batch_id} did not terminate in {timeout_s}s")


def _run_node(
    client: TestClient,
    wid: str,
    case_id: str,
    node_id: str,
    *,
    case_revision: int,
    version_id: str | None = None,
    expected_draft_updated_ts: float | None = None,
    inherit_unrun_identities_from_version_id: str | None = None,
    inherit_from_snapshot_id: str | None = None,
    preserve_unrun_sibling_identities: bool | str = False,
    batch_id: str | None = None,
    expect_status: int = 202,
) -> dict:
    bid = batch_id or str(uuid4())
    payload: dict = {"batch_id": bid, "case_revision": case_revision}
    if version_id is not None:
        payload["version_id"] = version_id
    if expected_draft_updated_ts is not None:
        payload["expected_draft_updated_ts"] = expected_draft_updated_ts
    if inherit_unrun_identities_from_version_id is not None:
        payload["inherit_unrun_identities_from_version_id"] = (
            inherit_unrun_identities_from_version_id
        )
    if inherit_from_snapshot_id is not None:
        payload["inherit_from_snapshot_id"] = inherit_from_snapshot_id
    if preserve_unrun_sibling_identities is not False:
        payload["preserve_unrun_sibling_identities"] = preserve_unrun_sibling_identities
    resp = client.post(
        f"/api/workflows/{wid}/cases/{case_id}/nodes/{node_id}/run",
        json=payload,
    )
    assert resp.status_code == expect_status, f"status={resp.status_code} body={resp.text}"
    if expect_status != 202:
        return resp.json()
    return _wait_batch_terminal(client, wid, bid)


def _setup_three_cases_base(client: TestClient, wid: str) -> dict:
    c_a = client.post(
        f"/api/workflows/{wid}/cases", json={"name": "CaseA_c36a494c", "copy_from": None}
    ).json()
    c_b = client.post(
        f"/api/workflows/{wid}/cases", json={"name": "CaseB_27e0ec9e", "copy_from": None}
    ).json()
    c_c = client.post(
        f"/api/workflows/{wid}/cases", json={"name": "CaseC_src_only", "copy_from": None}
    ).json()
    r_a = client.put(
        f"/api/workflows/{wid}/cases/{c_a['case_id']}/values",
        json={
            "revision": c_a["revision"],
            "values": {"input_dir": "/data/c36a494c", "floor_fix_x": 45.0},
        },
    ).json()
    r_b = client.put(
        f"/api/workflows/{wid}/cases/{c_b['case_id']}/values",
        json={
            "revision": c_b["revision"],
            "values": {"input_dir": "/data/27e0ec9e", "floor_fix_x": 45.0},
        },
    ).json()
    r_c = client.put(
        f"/api/workflows/{wid}/cases/{c_c['case_id']}/values",
        json={
            "revision": c_c["revision"],
            "values": {"input_dir": "/data/src_only", "floor_fix_x": 45.0},
        },
    ).json()

    base_vid = None
    snap_a = None
    for nid in ("src", "pi4_track", "init_tracks", "export_zv", "cam_node"):
        res = _run_node(
            client, wid, c_a["case_id"], nid, case_revision=r_a["revision"], version_id=base_vid
        )
        assert res["attempts"][0]["state"] == "done", res
        base_vid = res["attempts"][0]["version_id"]
        snap_a = res["attempts"][0]["snapshot_id"]

    snap_b = None
    for nid in ("src", "pi4_track", "init_tracks", "export_zv", "cam_node", "render_zv"):
        res = _run_node(
            client, wid, c_b["case_id"], nid, case_revision=r_b["revision"], version_id=base_vid
        )
        assert res["attempts"][0]["state"] == "done", res
        snap_b = res["attempts"][0]["snapshot_id"]

    res_c = _run_node(
        client, wid, c_c["case_id"], "src", case_revision=r_c["revision"], version_id=base_vid
    )
    assert res_c["attempts"][0]["state"] == "done", res_c
    snap_c = res_c["attempts"][0]["snapshot_id"]

    return {
        "base_vid": base_vid,
        "case_a": {**c_a, "revision": r_a["revision"], "snapshot_id": snap_a},
        "case_b": {**c_b, "revision": r_b["revision"], "snapshot_id": snap_b},
        "case_c": {**c_c, "revision": r_c["revision"], "snapshot_id": snap_c},
    }


def test_parallel_bumped_stage2_preserves_retired_and_drifted_siblings_across_all_cases(
    tmp_path, monkeypatch
):
    live_shas: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/ftgspp-init-tracks", "0.2.0"): INIT_OLD_SHA,
        ("k4d/ftgspp-export-k4d", "0.1.0"): EXPORT_SHA,
        ("k4d/build-camera", "0.1.0"): CAM_SHA,
        ("k4d/k4d-render", "0.1.0"): RENDER_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "sibling_e2e.sqlite")
    with TestClient(app) as client:
        _register_fake_node(app, tmp_path, live_shas=live_shas)
        wf = client.post(
            "/api/workflows",
            json={"name": "main-canvas", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_three_cases_base(client, wid)
        base_vid = setup["base_vid"]
        case_a, case_b, case_c = setup["case_a"], setup["case_b"], setup["case_c"]

        det_a0 = client.get(f"/api/snapshots/{case_a['snapshot_id']}").json()
        det_b0 = client.get(f"/api/snapshots/{case_b['snapshot_id']}").json()
        src_job_a = next(j for j in det_a0["jobs"] if j["graph_node_id"] == "src")
        pi4_job_a = next(j for j in det_a0["jobs"] if j["graph_node_id"] == "pi4_track")
        init_job_a = next(j for j in det_a0["jobs"] if j["graph_node_id"] == "init_tracks")
        pi4_job_b = next(j for j in det_b0["jobs"] if j["graph_node_id"] == "pi4_track")
        init_job_b = next(j for j in det_b0["jobs"] if j["graph_node_id"] == "init_tracks")
        render_job_b = next(j for j in det_b0["jobs"] if j["graph_node_id"] == "render_zv")

        # Retire 0.8.0+ (bump to 0.9.0+) AND drift ftgspp-init-tracks@0.2.0 on disk!
        live_shas[("k4d/pi4-segment-track", "0.8.0+")] = None
        live_shas[("k4d/pi4-segment-track", "0.9.0+")] = PI4_V090_SHA
        live_shas[("k4d/ftgspp-init-tracks", "0.2.0")] = INIT_NEW_SHA
        _register_fake_node(app, tmp_path, live_shas=live_shas)

        wf2 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "main-canvas",
                "base_updated_ts": wf["updated_ts"],
                "graph": _graph(include_parallel_v090=True).model_dump(mode="json"),
            },
        ).json()
        draft_ts = wf2["updated_ts"]

        # Negative guards: flag without base version -> 422; non-bool string -> 422.
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4_track_v090",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=draft_ts,
            preserve_unrun_sibling_identities=True,
            expect_status=422,
        )
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4_track_v090",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=draft_ts,
            inherit_unrun_identities_from_version_id=base_vid,
            preserve_unrun_sibling_identities="true",
            expect_status=422,
        )

        # Positive path: run ONLY pi4_track_v090 on Case A with preserve_unrun_sibling_identities=True.
        exec_before = len(executed)
        bid = str(uuid4())
        res = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4_track_v090",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=draft_ts,
            inherit_unrun_identities_from_version_id=base_vid,
            inherit_from_snapshot_id=case_a["snapshot_id"],
            preserve_unrun_sibling_identities=True,
            batch_id=bid,
        )
        att = res["attempts"][0]
        assert att["state"] == "done", att
        new_vid = att["version_id"]
        new_snap_a = att["snapshot_id"]
        assert new_vid != base_vid

        # Exactly ONE job executed: pi4_track_v090 consuming Case A's historical src handle.
        assert len(executed) == exec_before + 1
        assert executed[-1]["node_id"] == "pi4_track_v090"
        assert executed[-1]["alg"] == "k4d/pi4-segment-track@0.9.0+"
        assert executed[-1]["inputs"] == {"segment": src_job_a["output_handles"]["capture"]}

        # Idempotent retry succeeds; toggling preserve_unrun_sibling_identities under same batch_id -> 409.
        retry = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4_track_v090",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=draft_ts,
            inherit_unrun_identities_from_version_id=base_vid,
            inherit_from_snapshot_id=case_a["snapshot_id"],
            preserve_unrun_sibling_identities=True,
            batch_id=bid,
        )
        assert retry["attempts"][0]["attempt_id"] == att["attempt_id"]
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4_track_v090",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=draft_ts,
            inherit_unrun_identities_from_version_id=base_vid,
            inherit_from_snapshot_id=case_a["snapshot_id"],
            preserve_unrun_sibling_identities=False,
            batch_id=bid,
            expect_status=409,
        )

        # Case A retained ALL 5 prior completed nodes + new pi4_track_v090 = 6 jobs.
        det_a1 = client.get(f"/api/snapshots/{new_snap_a}").json()
        done_a1 = {j["graph_node_id"]: j["job_id"] for j in det_a1["jobs"] if j["state"] == "done"}
        assert set(done_a1) == {
            "src",
            "pi4_track",
            "init_tracks",
            "export_zv",
            "cam_node",
            "pi4_track_v090",
        }
        assert done_a1["pi4_track"] == pi4_job_a["job_id"]
        assert done_a1["init_tracks"] == init_job_a["job_id"]

        pinned_a1 = det_a1["case_evidence"]["pinned_upstream_identities"]["nodes"]
        # Ancestor src pinned without sibling scope; sibling pi4_track & init_tracks pinned with scope='sibling'.
        assert "src" in pinned_a1 and "scope" not in pinned_a1["src"]
        assert pinned_a1["pi4_track"]["scope"] == "sibling"
        assert pinned_a1["pi4_track"]["pinned_code_sha256"] == PI4_V080_SHA
        assert pinned_a1["pi4_track"]["live_code_status"] == "unavailable"
        assert pinned_a1["pi4_track"]["code_drifted"] is False
        assert pinned_a1["pi4_track"]["source_job_id"] == pi4_job_a["job_id"]
        assert pinned_a1["init_tracks"]["scope"] == "sibling"
        assert pinned_a1["init_tracks"]["pinned_code_sha256"] == INIT_OLD_SHA
        assert pinned_a1["init_tracks"]["live_code_status"] == "drifted"
        assert pinned_a1["init_tracks"]["live_code_sha256"] == INIT_NEW_SHA
        assert pinned_a1["init_tracks"]["code_drifted"] is True
        assert pinned_a1["init_tracks"]["source_job_id"] == init_job_a["job_id"]
        # Unexecuted sibling pi4_track_unused MUST NOT be pinned anywhere in version!
        assert "pi4_track_unused" not in pinned_a1

        # Verify Case B auto-synced to new_vid with ALL 6 of Case B's own jobs (zero cross-Case bleed).
        cs = client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()
        sync_b = next(
            a
            for a in cs["attempts"]
            if a["case_id"] == case_b["case_id"] and a["version_id"] == new_vid
        )
        assert sync_b["mode"] == "sync" and sync_b["state"] == "pending"
        assert sync_b["inherited_nodes"] == 6
        det_b1 = client.get(f"/api/snapshots/{sync_b['snapshot_id']}").json()
        done_b1 = {j["graph_node_id"]: j["job_id"] for j in det_b1["jobs"] if j["state"] == "done"}
        assert set(done_b1) == {
            "src",
            "pi4_track",
            "init_tracks",
            "export_zv",
            "cam_node",
            "render_zv",
        }
        assert done_b1["pi4_track"] == pi4_job_b["job_id"]
        assert done_b1["init_tracks"] == init_job_b["job_id"]
        assert done_b1["render_zv"] == render_job_b["job_id"]
        assert "pi4_track_v090" not in done_b1
        pinned_b1 = det_b1["case_evidence"]["pinned_upstream_identities"]["nodes"]
        assert pinned_b1["pi4_track"]["source_job_id"] == pi4_job_b["job_id"]
        assert pinned_b1["init_tracks"]["source_job_id"] == init_job_b["job_id"]
        assert "pi4_track_unused" not in pinned_b1

        # Verify Case C auto-synced with ONLY src and ZERO sibling pins (never forged!).
        sync_c = next(
            a
            for a in cs["attempts"]
            if a["case_id"] == case_c["case_id"] and a["version_id"] == new_vid
        )
        assert sync_c["inherited_nodes"] == 1
        det_c1 = client.get(f"/api/snapshots/{sync_c['snapshot_id']}").json()
        pinned_c1 = det_c1["case_evidence"]["pinned_upstream_identities"]["nodes"]
        assert set(pinned_c1.keys()) == {"src"}

        # Strict fail-closed re-run of pinned siblings on new_vid:
        # 1) Retired pi4_track (0.8.0+) fails closed.
        rerun_retired = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4_track",
            case_revision=case_a["revision"],
            version_id=new_vid,
        )
        assert rerun_retired["attempts"][0]["state"] == "failed"
        # 2) Drifted init_tracks (0.2.0) fails closed.
        rerun_drifted = _run_node(
            client,
            wid,
            case_a["case_id"],
            "init_tracks",
            case_revision=case_a["revision"],
            version_id=new_vid,
        )
        assert rerun_drifted["attempts"][0]["state"] == "failed"
        assert "无法核实所选版本的代码" in (rerun_drifted["attempts"][0]["error"] or "")
        # 3) Whole-graph full & incremental batches on new_vid fail closed.
        for wg_mode in ("full", "incremental"):
            wg_bid = str(uuid4())
            resp = client.post(
                f"/api/workflows/{wid}/cases/batches",
                json={
                    "batch_id": wg_bid,
                    "version_id": new_vid,
                    "case_ids": [case_a["case_id"]],
                    "mode": wg_mode,
                },
            )
            assert resp.status_code == 202, resp.text
            wg_done = _wait_batch_terminal(client, wid, wg_bid)
            assert wg_done["attempts"][0]["state"] == "failed"
        # Zero extra executions occurred across all fail-closed attempts!
        assert len(executed) == exec_before + 1

        # Downstream node render_zv on Case A can still execute cleanly on new_vid consuming Case A's export_zv!
        exp_job_a = next(j for j in det_a0["jobs"] if j["graph_node_id"] == "export_zv")
        cam_job_a = next(j for j in det_a0["jobs"] if j["graph_node_id"] == "cam_node")
        ren_a = _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv",
            case_revision=case_a["revision"],
            version_id=new_vid,
        )
        assert ren_a["attempts"][0]["state"] == "done", ren_a
        assert executed[-1]["node_id"] == "render_zv"
        assert executed[-1]["inputs"] == {
            "model": exp_job_a["output_handles"]["k4d"],
            "camera": cam_job_a["output_handles"]["camera"],
        }


def test_default_api_without_sibling_flag_keeps_legacy_behavior(tmp_path, monkeypatch):
    live_shas: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/ftgspp-init-tracks", "0.2.0"): INIT_OLD_SHA,
        ("k4d/ftgspp-export-k4d", "0.1.0"): EXPORT_SHA,
        ("k4d/build-camera", "0.1.0"): CAM_SHA,
        ("k4d/k4d-render", "0.1.0"): RENDER_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "legacy_default.sqlite")
    with TestClient(app) as client:
        _register_fake_node(app, tmp_path, live_shas=live_shas)
        wf = client.post(
            "/api/workflows",
            json={"name": "legacy-default", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_three_cases_base(client, wid)
        base_vid = setup["base_vid"]
        case_a, case_b = setup["case_a"], setup["case_b"]

        live_shas[("k4d/pi4-segment-track", "0.8.0+")] = None
        live_shas[("k4d/pi4-segment-track", "0.9.0+")] = PI4_V090_SHA
        live_shas[("k4d/ftgspp-init-tracks", "0.2.0")] = INIT_NEW_SHA
        _register_fake_node(app, tmp_path, live_shas=live_shas)

        wf2 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "legacy-default",
                "base_updated_ts": wf["updated_ts"],
                "graph": _graph(include_parallel_v090=True).model_dump(mode="json"),
            },
        ).json()

        # Omitting preserve_unrun_sibling_identities (default False) MUST NOT pin siblings.
        res = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4_track_v090",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=wf2["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
        )
        assert res["attempts"][0]["state"] == "done"
        det = client.get(f"/api/snapshots/{res['attempts'][0]['snapshot_id']}").json()
        pinned = det["case_evidence"]["pinned_upstream_identities"]["nodes"]
        assert "src" in pinned
        assert "pi4_track" not in pinned
        assert "init_tracks" not in pinned
        # Sibling Case B therefore loses drifted/retired pi4_track & downstream as before.
        cs = client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()
        sync_b = next(
            a
            for a in cs["attempts"]
            if a["case_id"] == case_b["case_id"]
            and a["version_id"] == res["attempts"][0]["version_id"]
        )
        assert sync_b["inherited_nodes"] == 2  # only src + cam_node


def test_sibling_param_variable_and_hash_lock_changes_invalidate_cleanly(tmp_path, monkeypatch):
    live_shas: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/ftgspp-init-tracks", "0.2.0"): INIT_OLD_SHA,
        ("k4d/ftgspp-export-k4d", "0.1.0"): EXPORT_SHA,
        ("k4d/build-camera", "0.1.0"): CAM_SHA,
        ("k4d/k4d-render", "0.1.0"): RENDER_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "sibling_inval.sqlite")
    with TestClient(app) as client:
        _register_fake_node(app, tmp_path, live_shas=live_shas)
        wf = client.post(
            "/api/workflows",
            json={"name": "inval", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_three_cases_base(client, wid)
        base_vid = setup["base_vid"]
        case_a, case_b = setup["case_a"], setup["case_b"]

        live_shas[("k4d/pi4-segment-track", "0.8.0+")] = None
        live_shas[("k4d/pi4-segment-track", "0.9.0+")] = PI4_V090_SHA
        live_shas[("k4d/ftgspp-init-tracks", "0.2.0")] = INIT_NEW_SHA
        _register_fake_node(app, tmp_path, live_shas=live_shas)

        # (a) Structural param edit on pi4_track (max_size 320 -> 512) disqualifies pi4_track AND downstream init_tracks/export_zv.
        wf_param_edit = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "inval",
                "base_updated_ts": wf["updated_ts"],
                "graph": _graph(include_parallel_v090=True, pi4_max_size=512).model_dump(
                    mode="json"
                ),
            },
        ).json()
        draft_row = client.portal.call(lambda: app.state.workflows.get_draft(wid))
        v_edit = client.portal.call(
            lambda: cases.frozen_definition(
                app,
                wid,
                draft_row,
                None,
                target="pi4_track_v090",
                case_id=case_a["case_id"],
                case_revision=str(case_a["revision"]),
                case_values={"input_dir": "/data/c36a494c", "floor_fix_x": 45.0},
                inherit_unrun_identities_from_version_id=base_vid,
                preserve_unrun_sibling_identities=True,
            )
        )
        v_edit_pinned = (
            (v_edit.graph.execution or {}).get("pinned_upstream_identities", {}).get("nodes", {})
        )
        assert "pi4_track" not in v_edit_pinned
        assert "init_tracks" not in v_edit_pinned
        assert "export_zv" not in v_edit_pinned

        # (b) Clean draft (no sticky recipe_dependencies hash lock):
        wf_clean = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "inval",
                "base_updated_ts": wf_param_edit["updated_ts"],
                "graph": _graph(include_parallel_v090=True).model_dump(mode="json"),
            },
        ).json()
        draft_clean = client.portal.call(lambda: app.state.workflows.get_draft(wid))

        # (c) version_id determinism: changing live drifted SHA on a pinned sibling MUST NOT change version_id!
        live_shas[("k4d/ftgspp-init-tracks", "0.2.0")] = "c" * 64
        v_det1 = client.portal.call(
            lambda: cases.frozen_definition(
                app,
                wid,
                draft_clean,
                None,
                target="pi4_track_v090",
                case_id=case_a["case_id"],
                case_revision=str(case_a["revision"]),
                case_values={"input_dir": "/data/c36a494c", "floor_fix_x": 45.0},
                inherit_unrun_identities_from_version_id=base_vid,
                preserve_unrun_sibling_identities=True,
            )
        )
        live_shas[("k4d/ftgspp-init-tracks", "0.2.0")] = "d" * 64
        v_det2 = client.portal.call(
            lambda: cases.frozen_definition(
                app,
                wid,
                draft_clean,
                None,
                target="pi4_track_v090",
                case_id=case_a["case_id"],
                case_revision=str(case_a["revision"]),
                case_values={"input_dir": "/data/c36a494c", "floor_fix_x": 45.0},
                inherit_unrun_identities_from_version_id=base_vid,
                preserve_unrun_sibling_identities=True,
            )
        )
        assert v_det1.version_id == v_det2.version_id
        assert v_det1.pinned_live_observations["init_tracks"]["live_code_sha256"] == "c" * 64
        assert v_det2.pinned_live_observations["init_tracks"]["live_code_sha256"] == "d" * 64
        live_shas[("k4d/ftgspp-init-tracks", "0.2.0")] = INIT_NEW_SHA

        # (d) Case B changes its own Case variable floor_fix_x (45 -> 30):
        # If BOTH Case A and Case B change floor_fix_x, ZERO Cases back pi4_track -> NOT pinned at all!
        r_b2 = client.put(
            f"/api/workflows/{wid}/cases/{case_b['case_id']}/values",
            json={
                "revision": case_b["revision"],
                "values": {"input_dir": "/data/27e0ec9e", "floor_fix_x": 30.0},
            },
        ).json()
        assert r_b2["revision"] == case_b["revision"] + 1
        r_a2 = client.put(
            f"/api/workflows/{wid}/cases/{case_a['case_id']}/values",
            json={
                "revision": case_a["revision"],
                "values": {"input_dir": "/data/c36a494c", "floor_fix_x": 12.0},
            },
        ).json()
        v_none = client.portal.call(
            lambda: cases.frozen_definition(
                app,
                wid,
                draft_clean,
                None,
                target="pi4_track_v090",
                case_id=case_a["case_id"],
                case_revision=str(r_a2["revision"]),
                case_values={"input_dir": "/data/c36a494c", "floor_fix_x": 12.0},
                inherit_unrun_identities_from_version_id=base_vid,
                preserve_unrun_sibling_identities=True,
            )
        )
        v_none_pinned = (
            (v_none.graph.execution or {}).get("pinned_upstream_identities", {}).get("nodes", {})
        )
        assert "pi4_track" not in v_none_pinned
        assert "init_tracks" not in v_none_pinned

        # (e) Restore Case A's floor_fix_x back to 45.0 while Case B stays at 30.0:
        # Case A backs & retains pi4_track + downstream, while Case B properly invalidates pi4_track + downstream!
        r_a3 = client.put(
            f"/api/workflows/{wid}/cases/{case_a['case_id']}/values",
            json={
                "revision": r_a2["revision"],
                "values": {"input_dir": "/data/c36a494c", "floor_fix_x": 45.0},
            },
        ).json()
        res = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4_track_v090",
            case_revision=r_a3["revision"],
            expected_draft_updated_ts=wf_clean["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
            inherit_from_snapshot_id=case_a["snapshot_id"],
            preserve_unrun_sibling_identities=True,
        )
        assert res["attempts"][0]["state"] == "done"
        new_vid = res["attempts"][0]["version_id"]
        # In v_det1, Case B backed render_zv; after Case B changed floor_fix_x=30, ZERO Cases back render_zv,
        # so render_zv is no longer pinned in new_vid (hence new_vid != v_det1.version_id).
        v_det1_pinned = (
            (v_det1.graph.execution or {}).get("pinned_upstream_identities", {}).get("nodes", {})
        )
        assert "render_zv" in v_det1_pinned
        assert new_vid != v_det1.version_id
        cs = client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()
        sync_b = next(
            a
            for a in cs["attempts"]
            if a["case_id"] == case_b["case_id"] and a["version_id"] == new_vid
        )
        det_b = client.get(f"/api/snapshots/{sync_b['snapshot_id']}").json()
        done_b = {j["graph_node_id"] for j in det_b["jobs"] if j["state"] == "done"}
        # Case B invalidated pi4_track + init_tracks + export_zv + render_zv, retaining only src + cam_node!
        assert done_b == {"src", "cam_node"}
        pinned_b = det_b["case_evidence"]["pinned_upstream_identities"]["nodes"]
        assert "pi4_track" not in pinned_b
        assert "init_tracks" not in pinned_b
        assert "render_zv" not in pinned_b

        # (f) Sticky recipe_dependencies hash lock mismatch on init_tracks disqualifies init_tracks + export_zv (keeps pi4_track).
        client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "inval",
                "base_updated_ts": wf_clean["updated_ts"],
                "graph": _graph(
                    include_parallel_v090=True,
                    recipe_dependencies=[
                        {"name": "k4d/ftgspp-init-tracks", "version": "0.2.0", "hash": INIT_NEW_SHA}
                    ],
                ).model_dump(mode="json"),
            },
        ).json()
        draft_lock = client.portal.call(lambda: app.state.workflows.get_draft(wid))
        v_lock = client.portal.call(
            lambda: cases.frozen_definition(
                app,
                wid,
                draft_lock,
                None,
                target="pi4_track_v090",
                case_id=case_a["case_id"],
                case_revision=str(r_a3["revision"]),
                case_values={"input_dir": "/data/c36a494c", "floor_fix_x": 45.0},
                inherit_unrun_identities_from_version_id=new_vid,
                preserve_unrun_sibling_identities=True,
            )
        )
        v_lock_pinned = (
            (v_lock.graph.execution or {}).get("pinned_upstream_identities", {}).get("nodes", {})
        )
        assert "pi4_track" in v_lock_pinned
        assert "init_tracks" not in v_lock_pinned
        assert "export_zv" not in v_lock_pinned


def test_sibling_pinning_gc_and_second_hop_after_origin_deletion(tmp_path, monkeypatch):
    live_shas: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/ftgspp-init-tracks", "0.2.0"): INIT_OLD_SHA,
        ("k4d/ftgspp-export-k4d", "0.1.0"): EXPORT_SHA,
        ("k4d/build-camera", "0.1.0"): CAM_SHA,
        ("k4d/k4d-render", "0.1.0"): RENDER_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "sibling_gc.sqlite")
    with TestClient(app) as client:
        _register_fake_node(app, tmp_path, live_shas=live_shas)
        wf = client.post(
            "/api/workflows",
            json={"name": "gc-hop2", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_three_cases_base(client, wid)
        base_vid = setup["base_vid"]
        case_a, case_b = setup["case_a"], setup["case_b"]
        det_a0 = client.get(f"/api/snapshots/{case_a['snapshot_id']}").json()
        exp_job_a = next(j for j in det_a0["jobs"] if j["graph_node_id"] == "export_zv")
        cam_job_a = next(j for j in det_a0["jobs"] if j["graph_node_id"] == "cam_node")

        # Retire 0.8.0+ -> 0.9.0+ and drift init_tracks.
        live_shas[("k4d/pi4-segment-track", "0.8.0+")] = None
        live_shas[("k4d/pi4-segment-track", "0.9.0+")] = PI4_V090_SHA
        live_shas[("k4d/ftgspp-init-tracks", "0.2.0")] = INIT_NEW_SHA
        _register_fake_node(app, tmp_path, live_shas=live_shas)

        wf2 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "gc-hop2",
                "base_updated_ts": wf["updated_ts"],
                "graph": _graph(include_parallel_v090=True).model_dump(mode="json"),
            },
        ).json()
        res1 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4_track_v090",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=wf2["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
            inherit_from_snapshot_id=case_a["snapshot_id"],
            preserve_unrun_sibling_identities=True,
        )
        assert res1["attempts"][0]["state"] == "done"
        v1 = res1["attempts"][0]["version_id"]
        snap_a1 = res1["attempts"][0]["snapshot_id"]

        # GC protection: deleting old base snapshots keeps all shared jobs & handles alive!
        for old_snap in (case_a["snapshot_id"], case_b["snapshot_id"]):
            prev = client.get(f"/api/snapshots/{old_snap}/deletion-preview").json()
            assert prev["jobs"]["shared_count"] >= 5
            assert prev["jobs"]["exclusive_count"] == 0
            del_r = client.delete(f"/api/snapshots/{old_snap}")
            assert del_r.status_code == 200, del_r.text
            ddata = del_r.json()
            assert ddata["jobs_removed"] == 0
            assert ddata["artifacts_removed_from_disk"] == 0

        # Handle from Case A's export_zv is still alive on DB & disk.
        h_exp = client.get(f"/api/handles/{exp_job_a['output_handles']['k4d']}").json()
        assert h_exp["deleted_ts"] is None

        # 2nd-hop edit: add render_hop2 downstream of retired pi4_track -> drifted init_tracks -> export_zv!
        wf3 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "gc-hop2",
                "base_updated_ts": wf2["updated_ts"],
                "graph": _graph(include_parallel_v090=True, include_render_hop2=True).model_dump(
                    mode="json"
                ),
            },
        ).json()
        res2 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_hop2",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=wf3["updated_ts"],
            inherit_unrun_identities_from_version_id=v1,
            inherit_from_snapshot_id=snap_a1,
            preserve_unrun_sibling_identities=True,
        )
        assert res2["attempts"][0]["state"] == "done", res2
        assert executed[-1]["node_id"] == "render_hop2"
        assert executed[-1]["inputs"] == {
            "model": exp_job_a["output_handles"]["k4d"],
            "camera": cam_job_a["output_handles"]["camera"],
        }
        # Both pi4_track_v090 (now a sibling!) AND pi4_track/init_tracks (now ancestors!) survived hop 2!
        det_a2 = client.get(f"/api/snapshots/{res2['attempts'][0]['snapshot_id']}").json()
        done_a2 = {j["graph_node_id"] for j in det_a2["jobs"] if j["state"] == "done"}
        assert {
            "src",
            "pi4_track",
            "init_tracks",
            "export_zv",
            "cam_node",
            "pi4_track_v090",
            "render_hop2",
        } <= done_a2


def test_sibling_pinning_concurrent_active_sibling_archived_exclusion_and_cas(
    tmp_path, monkeypatch
):
    live_shas: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/ftgspp-init-tracks", "0.2.0"): INIT_OLD_SHA,
        ("k4d/ftgspp-export-k4d", "0.1.0"): EXPORT_SHA,
        ("k4d/build-camera", "0.1.0"): CAM_SHA,
        ("k4d/k4d-render", "0.1.0"): RENDER_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "sibling_conc.sqlite")
    with TestClient(app) as client:
        _register_fake_node(app, tmp_path, live_shas=live_shas)
        wf = client.post(
            "/api/workflows",
            json={"name": "conc", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_three_cases_base(client, wid)
        base_vid = setup["base_vid"]
        case_a, case_b = setup["case_a"], setup["case_b"]

        # Create a 4th Case that runs pi4_track_unused, then ARCHIVE it -> archived Case MUST NOT back pi4_track_unused!
        c_arch = client.post(
            f"/api/workflows/{wid}/cases", json={"name": "CaseArchived", "copy_from": None}
        ).json()
        r_arch = client.put(
            f"/api/workflows/{wid}/cases/{c_arch['case_id']}/values",
            json={
                "revision": c_arch["revision"],
                "values": {"input_dir": "/data/arch", "floor_fix_x": 45.0},
            },
        ).json()
        for nid in ("src", "pi4_track_unused"):
            rr = _run_node(
                client,
                wid,
                c_arch["case_id"],
                nid,
                case_revision=r_arch["revision"],
                version_id=base_vid,
            )
            assert rr["attempts"][0]["state"] == "done"
        arch_resp = client.delete(f"/api/workflows/{wid}/cases/{c_arch['case_id']}")
        assert arch_resp.status_code == 200, arch_resp.text

        live_shas[("k4d/pi4-segment-track", "0.8.0+")] = None
        live_shas[("k4d/pi4-segment-track", "0.9.0+")] = PI4_V090_SHA
        live_shas[("k4d/ftgspp-init-tracks", "0.2.0")] = INIT_NEW_SHA
        _register_fake_node(app, tmp_path, live_shas=live_shas)

        wf2 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "conc",
                "base_updated_ts": wf["updated_ts"],
                "graph": _graph(include_parallel_v090=True).model_dump(mode="json"),
            },
        ).json()
        draft_ts = wf2["updated_ts"]

        # CAS rejections leave version table untouched.
        vers_before = {
            v["version_id"]
            for v in client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()["versions"]
        }
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4_track_v090",
            case_revision=case_a["revision"] + 7,
            expected_draft_updated_ts=draft_ts,
            inherit_unrun_identities_from_version_id=base_vid,
            preserve_unrun_sibling_identities=True,
            expect_status=409,
        )
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4_track_v090",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=draft_ts - 5.0,
            inherit_unrun_identities_from_version_id=base_vid,
            preserve_unrun_sibling_identities=True,
            expect_status=409,
        )
        vers_after = {
            v["version_id"]
            for v in client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()["versions"]
        }
        assert vers_after == vers_before

        # Simulate an active running attempt on sibling Case B while Case A runs pi4_track_v090.
        active_att_b = str(uuid4())

        async def _insert_active_b(conn):
            await conn.execute(
                "INSERT INTO case_attempts (attempt_id, workflow_id, case_id, version_id, batch_id, "
                "case_revision, values_json, state, created_ts, mode, target_node_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?, 'manual', 'render_zv')",
                (
                    active_att_b,
                    wid,
                    case_b["case_id"],
                    base_vid,
                    str(uuid4()),
                    str(case_b["revision"]),
                    json.dumps({"input_dir": "/data/27e0ec9e", "floor_fix_x": 45.0}),
                    time.time(),
                ),
            )

        client.portal.call(lambda: app.state.db.write(_insert_active_b))

        res = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4_track_v090",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=draft_ts,
            inherit_unrun_identities_from_version_id=base_vid,
            inherit_from_snapshot_id=case_a["snapshot_id"],
            preserve_unrun_sibling_identities=True,
        )
        assert res["attempts"][0]["state"] == "done", res
        new_vid = res["attempts"][0]["version_id"]
        det_a = client.get(f"/api/snapshots/{res['attempts'][0]['snapshot_id']}").json()
        pinned_a = det_a["case_evidence"]["pinned_upstream_identities"]["nodes"]
        assert "pi4_track" in pinned_a
        assert "init_tracks" in pinned_a
        # Archived Case MUST NOT back pi4_track_unused!
        assert "pi4_track_unused" not in pinned_a

        # Active sibling Case B was safely skipped (not interrupted, no conflicting sync attempt created).
        cs = client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()
        b_on_new = [
            a
            for a in cs["attempts"]
            if a["case_id"] == case_b["case_id"] and a["version_id"] == new_vid
        ]
        assert b_on_new == []
        b_active = next(a for a in cs["attempts"] if a["attempt_id"] == active_att_b)
        assert b_active["state"] == "running"


def test_s1_backing_ancestor_failure_propagates_downstream_including_excluded(
    tmp_path, monkeypatch
):
    """S1 regression covering all 3 review counterexamples + rejected-admission zero-new-version guard:
    1) Upstream sibling pi4_track missing job_code_identities & tampered params_json -> neither pi4_track
       nor downstream init_tracks / export_zv / render_zv may be pinned (retired 0.8.0+ or online 0.8.0+).
    2) Backing Case B's excluded shared ancestor src missing job_code_identities & tampered params_json ->
       Case B cannot back render_zv (no dangling sibling pin in version).
    3) Triggering Case A's own src missing job_code_identities -> admission rejects synchronously with 409
       and writes ZERO new case_versions rows.
    """
    live_shas: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/ftgspp-init-tracks", "0.2.0"): INIT_OLD_SHA,
        ("k4d/ftgspp-export-k4d", "0.1.0"): EXPORT_SHA,
        ("k4d/build-camera", "0.1.0"): CAM_SHA,
        ("k4d/k4d-render", "0.1.0"): RENDER_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed)

    # --- Subtest A: Counterexamples 1 & 2 (pi4_track broken on all Cases) ---
    app = create_app(db_path=tmp_path / "s1_pi4_broken.sqlite")
    with TestClient(app) as client:
        _register_fake_node(app, tmp_path, live_shas=live_shas)
        wf = client.post(
            "/api/workflows",
            json={"name": "s1-a", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_three_cases_base(client, wid)
        base_vid = setup["base_vid"]
        case_a, case_b = setup["case_a"], setup["case_b"]

        det_a0 = client.get(f"/api/snapshots/{case_a['snapshot_id']}").json()
        det_b0 = client.get(f"/api/snapshots/{case_b['snapshot_id']}").json()
        pi4_a = next(j["job_id"] for j in det_a0["jobs"] if j["graph_node_id"] == "pi4_track")
        pi4_b = next(j["job_id"] for j in det_b0["jobs"] if j["graph_node_id"] == "pi4_track")

        # Tamper pi4_track on BOTH Case A and Case B: delete job_code_identities + tamper params_json.
        async def _corrupt_pi4(conn):
            await conn.execute(
                "DELETE FROM job_code_identities WHERE job_id IN (?, ?)", (pi4_a, pi4_b)
            )
            await conn.execute(
                "UPDATE jobs SET params_json = ? WHERE job_id IN (?, ?)",
                (json.dumps({"floor_fix_x": 999.0, "max_size": 320}), pi4_a, pi4_b),
            )

        client.portal.call(lambda: app.state.db.write(_corrupt_pi4))

        # Counterexample 1: retire 0.8.0+, drift init_tracks.
        live_shas[("k4d/pi4-segment-track", "0.8.0+")] = None
        live_shas[("k4d/pi4-segment-track", "0.9.0+")] = PI4_V090_SHA
        live_shas[("k4d/ftgspp-init-tracks", "0.2.0")] = INIT_NEW_SHA
        _register_fake_node(app, tmp_path, live_shas=live_shas)

        wf2 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "s1-a",
                "base_updated_ts": wf["updated_ts"],
                "graph": _graph(include_parallel_v090=True).model_dump(mode="json"),
            },
        ).json()
        draft2 = client.portal.call(lambda: app.state.workflows.get_draft(wid))
        v_ce1 = client.portal.call(
            lambda: cases.frozen_definition(
                app,
                wid,
                draft2,
                None,
                target="pi4_track_v090",
                case_id=case_a["case_id"],
                case_revision=str(case_a["revision"]),
                case_values={"input_dir": "/data/c36a494c", "floor_fix_x": 45.0},
                inherit_unrun_identities_from_version_id=base_vid,
                preserve_unrun_sibling_identities=True,
            )
        )
        pinned_ce1 = set(
            (v_ce1.graph.execution or {}).get("pinned_upstream_identities", {}).get("nodes", ())
        )
        # Only independent valid nodes (src, cam_node) may be pinned; pi4_track + entire downstream MUST NOT!
        assert pinned_ce1 == {"src", "cam_node"}, pinned_ce1

        # Counterexample 2: 0.8.0+ still online with PI4_V080_SHA, only job_code_identities missing on pi4_track.
        async def _restore_pi4_params_only(conn):
            await conn.execute(
                "UPDATE jobs SET params_json = ? WHERE job_id IN (?, ?)",
                (json.dumps({"floor_fix_x": 45.0, "max_size": 320}), pi4_a, pi4_b),
            )

        client.portal.call(lambda: app.state.db.write(_restore_pi4_params_only))
        live_shas[("k4d/pi4-segment-track", "0.8.0+")] = PI4_V080_SHA
        _register_fake_node(app, tmp_path, live_shas=live_shas)

        res_ce2 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4_track_v090",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=wf2["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
            inherit_from_snapshot_id=case_a["snapshot_id"],
            preserve_unrun_sibling_identities=True,
        )
        assert res_ce2["attempts"][0]["state"] == "done", res_ce2
        det_ce2 = client.get(f"/api/snapshots/{res_ce2['attempts'][0]['snapshot_id']}").json()
        pinned_ce2 = set(det_ce2["case_evidence"]["pinned_upstream_identities"]["nodes"])
        # Neither pi4_track nor downstream init_tracks / export_zv / render_zv may be pinned!
        assert pinned_ce2 == {"src", "cam_node"}, pinned_ce2
        assert det_ce2["code_evidence"]["pi4_track"]["status"] == "unrecorded"

    # --- Subtest B: Counterexample 3 (excluded shared ancestor src corrupted on Case B, then Case A) ---
    live_shas[("k4d/pi4-segment-track", "0.8.0+")] = PI4_V080_SHA
    live_shas[("k4d/pi4-segment-track", "0.9.0+")] = None
    live_shas[("k4d/ftgspp-init-tracks", "0.2.0")] = INIT_OLD_SHA
    app2 = create_app(db_path=tmp_path / "s1_excluded_src.sqlite")
    with TestClient(app2) as client:
        _register_fake_node(app2, tmp_path, live_shas=live_shas)
        wf = client.post(
            "/api/workflows",
            json={"name": "s1-b", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_three_cases_base(client, wid)
        base_vid = setup["base_vid"]
        case_a, case_b = setup["case_a"], setup["case_b"]

        det_a0 = client.get(f"/api/snapshots/{case_a['snapshot_id']}").json()
        det_b0 = client.get(f"/api/snapshots/{case_b['snapshot_id']}").json()
        src_a = next(j["job_id"] for j in det_a0["jobs"] if j["graph_node_id"] == "src")
        src_b = next(j["job_id"] for j in det_b0["jobs"] if j["graph_node_id"] == "src")

        # Corrupt ONLY Case B's shared ancestor src (which is in `excluded` for target pi4_track_v090).
        async def _corrupt_src_b(conn):
            await conn.execute("DELETE FROM job_code_identities WHERE job_id = ?", (src_b,))
            await conn.execute(
                "UPDATE jobs SET params_json = ? WHERE job_id = ?",
                (json.dumps({"capture_dir": "/data/CORRUPTED"}), src_b),
            )

        client.portal.call(lambda: app2.state.db.write(_corrupt_src_b))

        live_shas[("k4d/pi4-segment-track", "0.8.0+")] = None
        live_shas[("k4d/pi4-segment-track", "0.9.0+")] = PI4_V090_SHA
        live_shas[("k4d/ftgspp-init-tracks", "0.2.0")] = INIT_NEW_SHA
        _register_fake_node(app2, tmp_path, live_shas=live_shas)

        wf2 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "s1-b",
                "base_updated_ts": wf["updated_ts"],
                "graph": _graph(include_parallel_v090=True).model_dump(mode="json"),
            },
        ).json()
        draft2 = client.portal.call(lambda: app2.state.workflows.get_draft(wid))
        v_ce3 = client.portal.call(
            lambda: cases.frozen_definition(
                app2,
                wid,
                draft2,
                None,
                target="pi4_track_v090",
                case_id=case_a["case_id"],
                case_revision=str(case_a["revision"]),
                case_values={"input_dir": "/data/c36a494c", "floor_fix_x": 45.0},
                inherit_unrun_identities_from_version_id=base_vid,
                preserve_unrun_sibling_identities=True,
            )
        )
        pinned_ce3 = set(
            (v_ce3.graph.execution or {}).get("pinned_upstream_identities", {}).get("nodes", ())
        )
        # Case A validly backs src, pi4_track, init_tracks, export_zv, cam_node.
        # Case B's src is corrupted, so Case B MUST NOT back render_zv (zero dangling sibling pin)!
        assert pinned_ce3 == {"src", "pi4_track", "init_tracks", "export_zv", "cam_node"}, (
            pinned_ce3
        )
        assert "render_zv" not in pinned_ce3

        # Now corrupt triggering Case A's src too -> request MUST reject with 409 and write ZERO new versions!
        vers_before = {
            v["version_id"]
            for v in client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()["versions"]
        }

        async def _corrupt_src_a(conn):
            await conn.execute("DELETE FROM job_code_identities WHERE job_id = ?", (src_a,))

        client.portal.call(lambda: app2.state.db.write(_corrupt_src_a))
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4_track_v090",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=wf2["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
            inherit_from_snapshot_id=case_a["snapshot_id"],
            preserve_unrun_sibling_identities=True,
            expect_status=409,
        )
        vers_after = {
            v["version_id"]
            for v in client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()["versions"]
        }
        assert vers_after == vers_before


def test_s2_sibling_sync_rejects_missing_job_code_identities_and_never_fabricates_recorded(
    tmp_path, monkeypatch
):
    """S2 regression: Case A is intact while Case B's pi4_track job lacks a job_code_identities row.
    When Case A runs parallel pi4_track_v090 with preserve_unrun_sibling_identities=True:
    - Case A validly backs & retains pi4_track + downstream.
    - Case B's auto-synced snapshot MUST NOT retain pi4_track or its downstream (init_tracks/export_zv/render_zv),
      MUST NOT mark code_evidence.pi4_track as 'recorded', and MUST NOT write pinned_upstream_identities for them.
    - Case C (never ran pi4_track) MUST also report code_evidence.pi4_track.status == 'unrecorded'.
    """
    live_shas: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/ftgspp-init-tracks", "0.2.0"): INIT_OLD_SHA,
        ("k4d/ftgspp-export-k4d", "0.1.0"): EXPORT_SHA,
        ("k4d/build-camera", "0.1.0"): CAM_SHA,
        ("k4d/k4d-render", "0.1.0"): RENDER_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "s2_missing_jci.sqlite")
    with TestClient(app) as client:
        _register_fake_node(app, tmp_path, live_shas=live_shas)
        wf = client.post(
            "/api/workflows",
            json={"name": "s2", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_three_cases_base(client, wid)
        base_vid = setup["base_vid"]
        case_a, case_b, case_c = setup["case_a"], setup["case_b"], setup["case_c"]

        det_b0 = client.get(f"/api/snapshots/{case_b['snapshot_id']}").json()
        pi4_b = next(j["job_id"] for j in det_b0["jobs"] if j["graph_node_id"] == "pi4_track")

        # Delete ONLY Case B's job_code_identities row for pi4_track (leave Case A intact).
        async def _del_jci_b(conn):
            await conn.execute("DELETE FROM job_code_identities WHERE job_id = ?", (pi4_b,))

        client.portal.call(lambda: app.state.db.write(_del_jci_b))

        live_shas[("k4d/pi4-segment-track", "0.8.0+")] = None
        live_shas[("k4d/pi4-segment-track", "0.9.0+")] = PI4_V090_SHA
        live_shas[("k4d/ftgspp-init-tracks", "0.2.0")] = INIT_NEW_SHA
        _register_fake_node(app, tmp_path, live_shas=live_shas)

        wf2 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "s2",
                "base_updated_ts": wf["updated_ts"],
                "graph": _graph(include_parallel_v090=True).model_dump(mode="json"),
            },
        ).json()
        res = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4_track_v090",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=wf2["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
            inherit_from_snapshot_id=case_a["snapshot_id"],
            preserve_unrun_sibling_identities=True,
        )
        assert res["attempts"][0]["state"] == "done", res
        new_vid = res["attempts"][0]["version_id"]

        # Case A retains all 6 nodes normally (backed by Case A's verified jobs).
        det_a1 = client.get(f"/api/snapshots/{res['attempts'][0]['snapshot_id']}").json()
        done_a1 = {j["graph_node_id"] for j in det_a1["jobs"] if j["state"] == "done"}
        assert done_a1 == {
            "src",
            "pi4_track",
            "init_tracks",
            "export_zv",
            "cam_node",
            "pi4_track_v090",
        }
        # Because Case B's pi4_track lacked job_code_identities, Case B also could NOT back render_zv (S1+S2)!
        assert "render_zv" not in det_a1["case_evidence"]["pinned_upstream_identities"]["nodes"]

        # Case B's synced snapshot MUST reject unverified pi4_track + cascade invalidate downstream!
        cs = client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()
        sync_b = next(
            a
            for a in cs["attempts"]
            if a["case_id"] == case_b["case_id"] and a["version_id"] == new_vid
        )
        det_b1 = client.get(f"/api/snapshots/{sync_b['snapshot_id']}").json()
        done_b1 = {j["graph_node_id"] for j in det_b1["jobs"] if j["state"] == "done"}
        assert done_b1 == {"src", "cam_node"}, done_b1
        assert det_b1["code_evidence"]["pi4_track"]["status"] == "unrecorded"
        assert det_b1["code_evidence"]["pi4_track"]["code_identity"] is None
        assert det_b1["code_evidence"]["init_tracks"]["status"] == "unrecorded"
        assert det_b1["code_evidence"]["init_tracks"]["code_identity"] is None
        pinned_b1 = set(det_b1["case_evidence"]["pinned_upstream_identities"]["nodes"])
        assert pinned_b1 == {"src", "cam_node"}, pinned_b1

        # Case C (never ran pi4_track) must also NOT have fabricated 'recorded' status on pi4_track/init_tracks!
        sync_c = next(
            a
            for a in cs["attempts"]
            if a["case_id"] == case_c["case_id"] and a["version_id"] == new_vid
        )
        det_c1 = client.get(f"/api/snapshots/{sync_c['snapshot_id']}").json()
        assert det_c1["code_evidence"]["pi4_track"]["status"] == "unrecorded"
        assert det_c1["code_evidence"]["pi4_track"]["code_identity"] is None
        assert det_c1["code_evidence"]["init_tracks"]["status"] == "unrecorded"
        assert det_c1["code_evidence"]["init_tracks"]["code_identity"] is None
        assert set(det_c1["case_evidence"]["pinned_upstream_identities"]["nodes"]) == {"src"}
