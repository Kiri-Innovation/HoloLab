"""Tests for explicit frozen-upstream code-identity pinning on single-node Case runs.

Covers:
1. Positive path: upstream pack source drifts on disk, new downstream node added
   to draft, single-node Case run with ``inherit_unrun_identities_from_version_id``
   (and optional ``inherit_from_snapshot_id``) inherits the exact Case's historical
   upstream artifacts, records ``pinned_upstream_identities`` + ``code_evidence`` +
   ``case_evidence.inherited_nodes``, and preserves sibling Cases without pollution.
2. Continuation on the newly frozen pinned version (e.g. second downstream node)
   retains ``pinned_upstream_identities`` and historical ``code_evidence``.
3. Strict fail-closed rerun of the drifted upstream node on the pinned version
   (both single-node and whole-graph batch) refuses to execute drifted code under
   the historical identity.
4. Negative guards:
   - wrong Case (no published snapshot on base version),
   - wrong ``inherit_from_snapshot_id`` (belongs to another Case or not latest),
   - wrong / foreign ``inherit_unrun_identities_from_version_id``,
   - both ``version_id`` and ``inherit_unrun_identities_from_version_id`` supplied,
   - ``inherit_from_snapshot_id`` without ``inherit_unrun_identities_from_version_id``,
   - Case variable / upstream param / structural wiring change invalidates upstream
     and rejects pinning (never reuses stale history under changed inputs),
   - stale ``case_revision`` / ``expected_draft_updated_ts`` CAS rejection,
   - ``batch_id`` idempotency & conflict (409 on different base version under same UUID),
   - all rejected requests leave existing snapshots & versions intact.
5. GC protection: deleting the old base-version snapshot keeps shared inherited
   upstream jobs & handles protected (``shared_count > 0``, physical files retained).
6. Default backward compatibility: omitting the new fields preserves existing
   behavior (drifted upstream invalidates downstream and fails closed).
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
PI4_OLD_SHA = "5" * 64
PI4_NEW_SHA = "6" * 64
EXPORT_SHA = "7" * 64
CAM_SHA = "8" * 64
RENDER_SHA = "9" * 64


def _catalog(*, include_render_zv: bool = False) -> list[dict]:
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
            "name": "k4d/pi4-segment-track",
            "version": "0.8.0+",
            "manifest_hash": "m-pi4",
            "inputs": {"segment": {"tags": ["capture"]}},
            "outputs": {"tracked_segment": {"tags": ["colmap4d"]}},
            "params": {"floor_fix_x": {"type": "float", "default": 45.0}},
        },
        {
            "name": "k4d/ftgspp-export-k4d",
            "version": "0.1.0",
            "manifest_hash": "m-exp",
            "inputs": {"state": {"tags": ["colmap4d"]}},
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
            "params": {
                "fps": {"type": "int", "default": 60},
                "frames": {"type": "int", "default": 30},
            },
        },
    ]
    if include_render_zv:
        items.append(
            {
                "name": "k4d/colmap4d-extract-single-cam",
                "version": "0.1.0",
                "manifest_hash": "m-ext",
                "inputs": {"colmap_4d": {"tags": ["colmap4d"]}},
                "outputs": {"camera": {"tags": ["colmap-single-cam"]}},
                "params": {"sensor_name": {"type": "string", "default": "cam10"}},
            }
        )
    return items


def _graph(
    *,
    include_render_zv: bool = False,
    include_extract_cam: bool = False,
    pi4_param_override: float | None = None,
    with_extra_downstream_var: bool = False,
    extra_unpinned_pi4: bool = False,
) -> WorkflowGraph:
    variables: dict[str, VariableDeclaration] = {
        "input_dir": VariableDeclaration(type="path", description="", default="/data/default"),
        "floor_fix_x": VariableDeclaration(type="float", description="", default=45.0),
    }
    if with_extra_downstream_var:
        variables["render_sensor_name"] = VariableDeclaration(
            type="string", description="", default="cam10"
        )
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
            "params": {"floor_fix_x": 45.0 if pi4_param_override is None else pi4_param_override},
            "param_bindings": {}
            if pi4_param_override is not None
            else {"floor_fix_x": "floor_fix_x"},
            "position": {"x": 200, "y": 0},
        },
        {
            "id": "export_zv",
            "kind": "algorithm",
            "algorithm_name": "k4d/ftgspp-export-k4d",
            "algorithm_version": "0.1.0",
            "assigned_node_id": "node-1",
            "params": {},
            "position": {"x": 400, "y": 0},
        },
        {
            "id": "cam_8875",
            "kind": "algorithm",
            "algorithm_name": "k4d/build-camera",
            "algorithm_version": "0.1.0",
            "assigned_node_id": "node-1",
            "params": {"fx": 2769.7},
            "position": {"x": 400, "y": 200},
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
            "target": "export_zv",
            "targetHandle": "state",
        },
    ]
    if extra_unpinned_pi4:
        nodes.append(
            {
                "id": "pi4_track_alt",
                "kind": "algorithm",
                "algorithm_name": "k4d/pi4-segment-track",
                "algorithm_version": "0.8.0+",
                "assigned_node_id": "node-1",
                "params": {"floor_fix_x": 45.0},
                "position": {"x": 200, "y": 300},
            }
        )
        edges.append(
            {
                "id": "e_alt",
                "source": "src",
                "sourceHandle": "capture",
                "target": "pi4_track_alt",
                "targetHandle": "segment",
            }
        )
    if include_extract_cam:
        nodes.append(
            {
                "id": "extract_cam",
                "kind": "algorithm",
                "algorithm_name": "k4d/colmap4d-extract-single-cam",
                "algorithm_version": "0.1.0",
                "assigned_node_id": "node-1",
                "params": {"sensor_name": "cam10"},
                "param_bindings": {"sensor_name": "render_sensor_name"}
                if with_extra_downstream_var
                else {},
                "position": {"x": 500, "y": 150},
            }
        )
        edges.append(
            {
                "id": "e_ext",
                "source": "pi4_track",
                "sourceHandle": "tracked_segment",
                "target": "extract_cam",
                "targetHandle": "colmap_4d",
            }
        )
    if include_render_zv:
        cam_src = "extract_cam" if include_extract_cam else "cam_8875"
        nodes.append(
            {
                "id": "render_zv_8875",
                "kind": "algorithm",
                "algorithm_name": "k4d/k4d-render",
                "algorithm_version": "0.1.0",
                "assigned_node_id": "node-1",
                "params": {"fps": 60, "frames": 30},
                "position": {"x": 700, "y": 0},
            }
        )
        edges.extend(
            [
                {
                    "id": "e_rm",
                    "source": "export_zv",
                    "sourceHandle": "k4d",
                    "target": "render_zv_8875",
                    "targetHandle": "model",
                },
                {
                    "id": "e_rc",
                    "source": cam_src,
                    "sourceHandle": "camera",
                    "target": "render_zv_8875",
                    "targetHandle": "camera",
                },
            ]
        )
    return WorkflowGraph(variables=variables, nodes=nodes, edges=edges)


def _install_fake_runtime(
    monkeypatch,
    live_shas_by_pack: dict[str, str | None],
    executed_runs: list[dict],
    *,
    include_extract: bool = False,
):
    catalog = _catalog(include_render_zv=include_extract)
    port_by_alg = {
        "k4d/rig-capture-source": ("capture", ["capture"]),
        "k4d/pi4-segment-track": ("tracked_segment", ["colmap4d"]),
        "k4d/ftgspp-export-k4d": ("k4d", ["k4d"]),
        "k4d/build-camera": ("camera", ["colmap-single-cam"]),
        "k4d/colmap4d-extract-single-cam": ("camera", ["colmap-single-cam"]),
        "k4d/k4d-render": ("video", ["video-source"]),
    }

    async def fake_route(app, graph, *, required=None, **kwargs):
        routing = {}
        for node in graph.nodes:
            if node.kind == "algorithm":
                node.assigned_node_id = "node-1"
                routing[node.id] = "bound"
        return {
            "revision": 0,
            "bindings": {"default": "node-1"},
            "issues": [],
            "reports": {},
            "routing": routing,
        }

    async def fake_capture(app, graph, *, required=None, preverified=None):
        for node in graph.nodes:
            if node.kind != "algorithm":
                continue
            if required is not None and node.id not in required:
                continue
            sha = live_shas_by_pack.get(node.algorithm_name)
            if sha is None:
                raise ValueError(f"{node.id}: pack missing")
            node.code_identity = {"sha256": sha}

    async def fake_prepare(app, graph, *, required=None, timing_id=None, **kwargs):
        out = graph.model_copy(deep=True)
        for node in out.nodes:
            if node.kind == "algorithm":
                node.assigned_node_id = "node-1"
                if required is None or node.id in required:
                    sha = live_shas_by_pack.get(node.algorithm_name)
                    node.code_identity = {"sha256": sha} if sha else None
                else:
                    node.code_identity = None
        out.execution = {
            "version": 1,
            "prepared_nodes": list(required or [n.id for n in out.nodes if n.kind == "algorithm"]),
            "issues": [],
            "packs": catalog,
            "variable_values": dict(out.variable_values),
            "resolved_variables": dict(out.variable_values),
        }
        return out

    def fake_validate(registry, prepared, *, target_node_id=None):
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
                    "job_id": jid,
                    "handle_id": hid,
                    "inputs": wired_inputs,
                    "sha": sha,
                }
            )

    monkeypatch.setattr(device_bindings, "resolve_devices", fake_route)
    monkeypatch.setattr(cases, "capture_code_identities", fake_capture)
    monkeypatch.setattr(cases, "prepare_execution", fake_prepare)
    monkeypatch.setattr(case_node_run, "prepare_execution", fake_prepare)
    monkeypatch.setattr(case_node_run, "validate_prepared_graph", fake_validate)
    monkeypatch.setattr(case_node_run, "run_snapshot", fake_run_snapshot)
    monkeypatch.setattr(cases, "async_catalog_for_graph", AsyncMock(return_value=catalog))
    monkeypatch.setattr(
        "hololab.gateway.case_fork_sync.async_catalog_for_graph",
        AsyncMock(return_value=catalog),
    )


def _register_fake_node(app, tmp_path, *, include_extract: bool = False):
    packs = [
        PackInventoryEntry(
            name=p["name"],
            version=p["version"],
            manifest_hash=p["manifest_hash"],
            inputs=p["inputs"],
            outputs=p["outputs"],
            params=p["params"],
        )
        for p in _catalog(include_render_zv=include_extract)
    ]
    session = NodeSession(
        node_id="node-1",
        session_id="sess-1",
        node_name="Kiri4090",
        ws=SimpleNamespace(send_text=AsyncMock()),
        advertised_url=None,
        gpu=GpuInfo(),
        packs=packs,
        protocol_v=1,
        workspace_root=str(tmp_path),
    )
    app.state.registry._sessions["node-1"] = session


def _wait_batch_terminal(
    client: TestClient, wid: str, batch_id: str, timeout_s: float = 5.0
) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        resp = client.get(f"/api/workflows/{wid}/cases/batches/{batch_id}")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        states = [a["state"] for a in data["attempts"]]
        if all(s not in ("queued", "running", "recovering") for s in states):
            return data
        time.sleep(0.02)
    raise AssertionError(f"batch {batch_id} did not settle in time")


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
    batch_id: str | None = None,
    expect_status: int = 202,
) -> dict:
    bid = batch_id or str(uuid4())
    payload: dict = {
        "batch_id": bid,
        "version_id": version_id,
        "case_revision": case_revision,
    }
    if expected_draft_updated_ts is not None:
        payload["expected_draft_updated_ts"] = expected_draft_updated_ts
    if inherit_unrun_identities_from_version_id is not None:
        payload["inherit_unrun_identities_from_version_id"] = (
            inherit_unrun_identities_from_version_id
        )
    if inherit_from_snapshot_id is not None:
        payload["inherit_from_snapshot_id"] = inherit_from_snapshot_id
    resp = client.post(f"/api/workflows/{wid}/cases/{case_id}/nodes/{node_id}/run", json=payload)
    assert resp.status_code == expect_status, f"{resp.status_code}: {resp.text}"
    if expect_status != 202:
        return resp.json()
    return _wait_batch_terminal(client, wid, bid)


def _setup_two_case_base(client: TestClient, wid: str, executed: list[dict]):
    """Run full base chain (src -> pi4_track -> export_zv, plus cam_8875) for Case A and Case B."""
    c_a = client.post(
        f"/api/workflows/{wid}/cases", json={"name": "case_8875", "copy_from": None}
    ).json()
    c_b = client.post(
        f"/api/workflows/{wid}/cases", json={"name": "case_other", "copy_from": None}
    ).json()
    c_empty = client.post(
        f"/api/workflows/{wid}/cases", json={"name": "case_empty", "copy_from": None}
    ).json()

    r_a = client.put(
        f"/api/workflows/{wid}/cases/{c_a['case_id']}/values",
        json={"revision": 0, "values": {"input_dir": "/data/8875", "floor_fix_x": 45.0}},
    ).json()
    r_b = client.put(
        f"/api/workflows/{wid}/cases/{c_b['case_id']}/values",
        json={"revision": 0, "values": {"input_dir": "/data/other", "floor_fix_x": 45.0}},
    ).json()

    base_vid = None
    snap_a = None
    for nid in ("src", "pi4_track", "export_zv", "cam_8875"):
        res = _run_node(
            client, wid, c_a["case_id"], nid, case_revision=r_a["revision"], version_id=base_vid
        )
        assert res["attempts"][0]["state"] == "done", res
        base_vid = res["attempts"][0]["version_id"]
        snap_a = res["attempts"][0]["snapshot_id"]

    snap_b = None
    for nid in ("src", "pi4_track", "export_zv", "cam_8875"):
        res = _run_node(
            client, wid, c_b["case_id"], nid, case_revision=r_b["revision"], version_id=base_vid
        )
        assert res["attempts"][0]["state"] == "done", res
        snap_b = res["attempts"][0]["snapshot_id"]

    return {
        "base_vid": base_vid,
        "case_a": {**c_a, "revision": r_a["revision"], "snapshot_id": snap_a},
        "case_b": {**c_b, "revision": r_b["revision"], "snapshot_id": snap_b},
        "case_empty": {**c_empty, "revision": 0},
    }


def test_pinned_upstream_e2e_provenance_isolation_rerun_and_gc(tmp_path, monkeypatch):
    live_shas = {
        "k4d/rig-capture-source": SRC_SHA,
        "k4d/pi4-segment-track": PI4_OLD_SHA,
        "k4d/ftgspp-export-k4d": EXPORT_SHA,
        "k4d/build-camera": CAM_SHA,
        "k4d/k4d-render": RENDER_SHA,
        "k4d/colmap4d-extract-single-cam": CAM_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed, include_extract=True)

    app = create_app(db_path=tmp_path / "hololab.sqlite")
    with TestClient(app) as client:
        _register_fake_node(app, tmp_path, include_extract=True)
        wf = client.post(
            "/api/workflows",
            json={
                "name": "main-canvas",
                "graph": _graph(extra_unpinned_pi4=True).model_dump(mode="json"),
            },
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_two_case_base(client, wid, executed)
        base_vid = setup["base_vid"]
        case_a = setup["case_a"]
        case_b = setup["case_b"]
        case_empty = setup["case_empty"]

        # Record Case A's original pi4 job & export_zv handle before drift.
        snap_a_detail = client.get(f"/api/snapshots/{case_a['snapshot_id']}").json()
        pi4_job_a = next(j for j in snap_a_detail["jobs"] if j["graph_node_id"] == "pi4_track")
        exp_job_a = next(j for j in snap_a_detail["jobs"] if j["graph_node_id"] == "export_zv")
        cam_job_a = next(j for j in snap_a_detail["jobs"] if j["graph_node_id"] == "cam_8875")

        snap_b_detail = client.get(f"/api/snapshots/{case_b['snapshot_id']}").json()
        pi4_job_b = next(j for j in snap_b_detail["jobs"] if j["graph_node_id"] == "pi4_track")

        # Simulate live Pi4 source drift on disk (5058e284 -> 2812aa4c).
        live_shas["k4d/pi4-segment-track"] = PI4_NEW_SHA

        # Add new shared downstream render node to draft.
        updated_wf = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "main-canvas",
                "base_updated_ts": wf["updated_ts"],
                "graph": _graph(include_render_zv=True, extra_unpinned_pi4=True).model_dump(
                    mode="json"
                ),
            },
        ).json()
        draft_ts = updated_wf["updated_ts"]

        # 1) Default API (no pinning) MUST remain unchanged: drifted pi4 invalidates export_zv.
        default_res = _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=draft_ts,
        )
        assert default_res["attempts"][0]["state"] == "failed"
        assert "export_zv" in (default_res["attempts"][0]["error"] or "")

        # 2) Negative validations before creating any pinned version (none may add a case_versions row).
        versions_before = {
            v["version_id"]
            for v in client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()["versions"]
        }
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            version_id=base_vid,
            inherit_unrun_identities_from_version_id=base_vid,
            expect_status=422,
        )
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            inherit_from_snapshot_id=case_a["snapshot_id"],
            expect_status=422,
        )
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            inherit_unrun_identities_from_version_id="nonexistent-version",
            expect_status=404,
        )
        # Wrong Case (no published snapshot on base_vid) -> 409
        _run_node(
            client,
            wid,
            case_empty["case_id"],
            "render_zv_8875",
            case_revision=case_empty["revision"],
            inherit_unrun_identities_from_version_id=base_vid,
            expect_status=409,
        )
        # Cross-Case snapshot mismatch (Case B's snapshot passed for Case A) -> 404
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            inherit_unrun_identities_from_version_id=base_vid,
            inherit_from_snapshot_id=case_b["snapshot_id"],
            expect_status=404,
        )
        # Stale CAS revision -> 409
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"] + 99,
            inherit_unrun_identities_from_version_id=base_vid,
            expect_status=409,
        )
        # Stale draft timestamp -> 409
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=draft_ts - 10.0,
            inherit_unrun_identities_from_version_id=base_vid,
            expect_status=409,
        )
        versions_after_negatives = {
            v["version_id"]
            for v in client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()["versions"]
        }
        assert versions_after_negatives == versions_before

        # 3) Positive path with exact Case A + base_vid + source snapshot pinning.
        pinned_batch_id = str(uuid4())
        pinned_res = _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=draft_ts,
            inherit_unrun_identities_from_version_id=base_vid,
            inherit_from_snapshot_id=case_a["snapshot_id"],
            batch_id=pinned_batch_id,
        )
        att = pinned_res["attempts"][0]
        assert att["state"] == "done", att
        new_vid = att["version_id"]
        new_snap_a = att["snapshot_id"]
        assert new_vid != base_vid
        assert new_snap_a != case_a["snapshot_id"]

        # Idempotent retry with identical batch_id returns same attempt; changed base_vid returns 409.
        retry = _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=draft_ts,
            inherit_unrun_identities_from_version_id=base_vid,
            inherit_from_snapshot_id=case_a["snapshot_id"],
            batch_id=pinned_batch_id,
        )
        assert retry["attempts"][0]["attempt_id"] == att["attempt_id"]
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=draft_ts,
            inherit_unrun_identities_from_version_id="other-version",
            batch_id=pinned_batch_id,
            expect_status=409,
        )

        # Verify render_zv_8875 consumed Case A's EXACT historical handles (zero Pi4 rerun).
        render_run = executed[-1]
        assert render_run["node_id"] == "render_zv_8875"
        assert render_run["inputs"] == {
            "model": exp_job_a["output_handles"]["k4d"],
            "camera": cam_job_a["output_handles"]["camera"],
        }

        # Verify API provenance & drift visibility on new snapshot.
        new_detail = client.get(f"/api/snapshots/{new_snap_a}").json()
        assert new_detail["code_evidence"]["pi4_track"]["code_identity"]["sha256"] == PI4_OLD_SHA
        pinned_info = new_detail["case_evidence"]["pinned_upstream_identities"]
        assert pinned_info["base_version_id"] == base_vid
        assert pinned_info["case_id"] == case_a["case_id"]
        assert pinned_info["source_snapshot_id"] == case_a["snapshot_id"]
        assert "pi4_track" in pinned_info["nodes"]
        assert "pi4_track_alt" not in pinned_info["nodes"]  # non-ancestor was NOT pinned
        pi4_pin = pinned_info["nodes"]["pi4_track"]
        assert pi4_pin["pinned_code_sha256"] == PI4_OLD_SHA
        assert pi4_pin["live_code_sha256"] == PI4_NEW_SHA
        assert pi4_pin["code_drifted"] is True
        assert pi4_pin["live_code_status"] == "drifted"
        assert pi4_pin["source_job_id"] == pi4_job_a["job_id"]
        exp_pin = pinned_info["nodes"]["export_zv"]
        assert exp_pin["code_drifted"] is False
        assert exp_pin["live_code_status"] == "matched"
        assert exp_pin["live_code_sha256"] == EXPORT_SHA

        # Default unpinned request AFTER V_pinned exists MUST NOT silently reuse V_pinned.
        unpinned_after = _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=draft_ts,
        )
        assert unpinned_after["attempts"][0]["version_id"] != new_vid
        assert unpinned_after["attempts"][0]["state"] == "failed"

        # Verify sibling Case B auto-synced to new_vid with Case B's OWN pi4 job (zero cross-Case bleed).
        cases_state = client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()
        sync_b = next(
            a
            for a in cases_state["attempts"]
            if a["case_id"] == case_b["case_id"] and a["version_id"] == new_vid
        )
        assert sync_b["mode"] == "sync" and sync_b["state"] == "pending"
        sync_b_detail = client.get(f"/api/snapshots/{sync_b['snapshot_id']}").json()
        b_pin = sync_b_detail["case_evidence"]["pinned_upstream_identities"]["nodes"]["pi4_track"]
        assert b_pin["source_job_id"] == pi4_job_b["job_id"]
        assert (
            sync_b_detail["case_evidence"]["pinned_upstream_identities"]["case_id"]
            == case_b["case_id"]
        )

        # Running render_zv_8875 for Case B on new_vid MUST consume Case B's OWN handles (never Case A's)
        # and Continue cleanly on Case B's synced snapshot while keeping Case B's pinned provenance.
        exp_job_b = next(j for j in snap_b_detail["jobs"] if j["graph_node_id"] == "export_zv")
        cam_job_b = next(j for j in snap_b_detail["jobs"] if j["graph_node_id"] == "cam_8875")
        b_render = _run_node(
            client,
            wid,
            case_b["case_id"],
            "render_zv_8875",
            case_revision=case_b["revision"],
            version_id=new_vid,
        )
        assert b_render["attempts"][0]["state"] == "done", b_render
        assert b_render["attempts"][0]["snapshot_id"] == sync_b["snapshot_id"]
        b_run = executed[-1]
        assert b_run["inputs"] == {
            "model": exp_job_b["output_handles"]["k4d"],
            "camera": cam_job_b["output_handles"]["camera"],
        }
        assert b_run["inputs"]["model"] != exp_job_a["output_handles"]["k4d"]
        b_after_detail = client.get(f"/api/snapshots/{sync_b['snapshot_id']}").json()
        assert (
            b_after_detail["case_evidence"]["pinned_upstream_identities"]["nodes"]["pi4_track"][
                "source_job_id"
            ]
            == pi4_job_b["job_id"]
        )

        # Case empty (no pi4 job) must NOT have false pinned_upstream_identities on its synced snapshot.
        sync_empty = next(
            a
            for a in cases_state["attempts"]
            if a["case_id"] == case_empty["case_id"] and a["version_id"] == new_vid
        )
        sync_empty_detail = client.get(f"/api/snapshots/{sync_empty['snapshot_id']}").json()
        assert sync_empty_detail["case_evidence"].get("pinned_upstream_identities") is None

        # 4) Re-running drifted pi4_track on new_vid MUST fail closed (cannot run PI4_NEW_SHA as PI4_OLD_SHA).
        rerun_pi4 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4_track",
            case_revision=case_a["revision"],
            version_id=new_vid,
        )
        assert rerun_pi4["attempts"][0]["state"] == "failed"
        assert "无法核实所选版本的代码" in (rerun_pi4["attempts"][0]["error"] or "")

        # Whole-graph full & incremental batches on new_vid MUST also fail closed at drifted pi4_track.
        for wg_mode in ("full", "incremental"):
            wg_batch_id = str(uuid4())
            wg_resp = client.post(
                f"/api/workflows/{wid}/cases/batches",
                json={
                    "batch_id": wg_batch_id,
                    "version_id": new_vid,
                    "case_ids": [case_a["case_id"]],
                    "mode": wg_mode,
                },
            )
            assert wg_resp.status_code == 202, wg_resp.text
            wg_done = _wait_batch_terminal(client, wid, wg_batch_id)
            assert wg_done["attempts"][0]["state"] == "failed"
            assert "pi4_track" in (wg_done["attempts"][0]["error"] or "")

        # 5) GC protection: deletion preview for Case A's old base snapshot MUST classify shared jobs as protected.
        preview = client.get(f"/api/snapshots/{case_a['snapshot_id']}/deletion-preview").json()
        assert preview["jobs"]["shared_count"] >= 4
        assert preview["artifacts"]["shared_count"] >= 4
        assert preview["jobs"]["exclusive_count"] == 0

        # Deleting the old base snapshot MUST keep shared jobs & handles alive for new_snap_a.
        del_resp = client.delete(f"/api/snapshots/{case_a['snapshot_id']}")
        assert del_resp.status_code == 200, del_resp.text
        del_data = del_resp.json()
        assert del_data["jobs_removed"] == 0
        assert del_data["jobs_kept_shared"] >= 4
        assert del_data["artifacts_removed_from_disk"] == 0
        assert del_data["artifacts_kept_shared"] >= 4
        # Surviving handle from old export_zv remains live (deleted_ts is None).
        h_resp = client.get(f"/api/handles/{exp_job_a['output_handles']['k4d']}")
        assert h_resp.status_code == 200
        assert h_resp.json().get("deleted_ts") is None


def test_pinned_upstream_rejects_changed_case_values_and_structural_edits(tmp_path, monkeypatch):
    live_shas = {
        "k4d/rig-capture-source": SRC_SHA,
        "k4d/pi4-segment-track": PI4_OLD_SHA,
        "k4d/ftgspp-export-k4d": EXPORT_SHA,
        "k4d/build-camera": CAM_SHA,
        "k4d/k4d-render": RENDER_SHA,
        "k4d/colmap4d-extract-single-cam": CAM_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed, include_extract=True)

    app = create_app(db_path=tmp_path / "hololab.sqlite")
    with TestClient(app) as client:
        _register_fake_node(app, tmp_path, include_extract=True)
        wf = client.post(
            "/api/workflows",
            json={"name": "main-canvas", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_two_case_base(client, wid, executed)
        base_vid = setup["base_vid"]
        case_a = setup["case_a"]
        case_b = setup["case_b"]

        live_shas["k4d/pi4-segment-track"] = PI4_NEW_SHA

        # (a) Structural/param change on pi4_track itself -> MUST reject pinning with 409.
        wf2 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "main-canvas",
                "base_updated_ts": wf["updated_ts"],
                "graph": _graph(include_render_zv=True, pi4_param_override=12.0).model_dump(
                    mode="json"
                ),
            },
        ).json()
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=wf2["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
            expect_status=409,
        )

        # (b) Restore clean pi4_track + add new downstream extract_cam + render_zv with new downstream variable.
        wf3 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "main-canvas",
                "base_updated_ts": wf2["updated_ts"],
                "graph": _graph(
                    include_render_zv=True,
                    include_extract_cam=True,
                    with_extra_downstream_var=True,
                ).model_dump(mode="json"),
            },
        ).json()

        # Case B changes upstream-bound variable `floor_fix_x` -> MUST reject pinning with 409.
        upd_b = client.put(
            f"/api/workflows/{wid}/cases/{case_b['case_id']}/values",
            json={
                "revision": case_b["revision"],
                "values": {"input_dir": "/data/other", "floor_fix_x": 99.0},
            },
        ).json()
        _run_node(
            client,
            wid,
            case_b["case_id"],
            "extract_cam",
            case_revision=upd_b["revision"],
            expected_draft_updated_ts=wf3["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
            expect_status=409,
        )

        # Case A ONLY adds value for brand-new downstream variable `render_sensor_name` (upstream unchanged):
        # 1) extract_cam succeeds via pinning and freezes V_new;
        # 2) render_zv_8875 continues cleanly on V_new preserving pinned_upstream_identities.
        upd_a = client.put(
            f"/api/workflows/{wid}/cases/{case_a['case_id']}/values",
            json={
                "revision": case_a["revision"],
                "values": {
                    "input_dir": "/data/8875",
                    "floor_fix_x": 45.0,
                    "render_sensor_name": "cam9",
                },
            },
        ).json()
        ext_res = _run_node(
            client,
            wid,
            case_a["case_id"],
            "extract_cam",
            case_revision=upd_a["revision"],
            expected_draft_updated_ts=wf3["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
        )
        assert ext_res["attempts"][0]["state"] == "done", ext_res
        v_new = ext_res["attempts"][0]["version_id"]
        s_ext = ext_res["attempts"][0]["snapshot_id"]

        ren_res = _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=upd_a["revision"],
            version_id=v_new,
        )
        assert ren_res["attempts"][0]["state"] == "done", ren_res
        s_ren = ren_res["attempts"][0]["snapshot_id"]
        assert s_ren == s_ext  # Continued cleanly on V_new!
        detail = client.get(f"/api/snapshots/{s_ren}").json()
        assert (
            detail["case_evidence"]["pinned_upstream_identities"]["nodes"]["pi4_track"][
                "code_drifted"
            ]
            is True
        )
        assert detail["code_evidence"]["pi4_track"]["code_identity"]["sha256"] == PI4_OLD_SHA


def test_pinned_upstream_rejects_deleted_handle_and_active_base_attempt(tmp_path, monkeypatch):
    live_shas = {
        "k4d/rig-capture-source": SRC_SHA,
        "k4d/pi4-segment-track": PI4_OLD_SHA,
        "k4d/ftgspp-export-k4d": EXPORT_SHA,
        "k4d/build-camera": CAM_SHA,
        "k4d/k4d-render": RENDER_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "hololab.sqlite")
    with TestClient(app) as client:
        _register_fake_node(app, tmp_path)
        wf = client.post(
            "/api/workflows",
            json={"name": "main-canvas", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_two_case_base(client, wid, executed)
        base_vid = setup["base_vid"]
        case_a = setup["case_a"]
        case_b = setup["case_b"]

        live_shas["k4d/pi4-segment-track"] = PI4_NEW_SHA
        wf2 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "main-canvas",
                "base_updated_ts": wf["updated_ts"],
                "graph": _graph(include_render_zv=True).model_dump(mode="json"),
            },
        ).json()

        # (1) Mark Case A's export_zv handle deleted -> MUST reject pinning with 409 and add no version.
        snap_a_detail = client.get(f"/api/snapshots/{case_a['snapshot_id']}").json()
        exp_handle_a = next(
            j["output_handles"]["k4d"]
            for j in snap_a_detail["jobs"]
            if j["graph_node_id"] == "export_zv"
        )

        async def _tombstone_handle(conn):
            await conn.execute(
                "UPDATE handles SET deleted_ts=? WHERE handle_id=?",
                (time.time(), exp_handle_a),
            )

        client.portal.call(lambda: app.state.db.write(_tombstone_handle))
        versions_before = {
            v["version_id"]
            for v in client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()["versions"]
        }
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=wf2["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
            expect_status=409,
        )

        # (2) Simulate an active running attempt on base_vid for Case B -> MUST reject pinning with 409.
        async def _insert_active_attempt(conn):
            await conn.execute(
                "INSERT INTO case_attempts (attempt_id, workflow_id, case_id, version_id, batch_id, "
                "case_revision, values_json, snapshot_id, state, created_ts, mode, target_node_id, snapshot_published) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    str(uuid4()),
                    wid,
                    case_b["case_id"],
                    base_vid,
                    str(uuid4()),
                    str(case_b["revision"]),
                    json.dumps({"input_dir": "/data/other", "floor_fix_x": 45.0}),
                    case_b["snapshot_id"],
                    "running",
                    time.time(),
                    "full",
                    "export_zv",
                    1,
                ),
            )

        client.portal.call(lambda: app.state.db.write(_insert_active_attempt))
        _run_node(
            client,
            wid,
            case_b["case_id"],
            "render_zv_8875",
            case_revision=case_b["revision"],
            expected_draft_updated_ts=wf2["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
            expect_status=409,
        )

        versions_after = {
            v["version_id"]
            for v in client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()["versions"]
        }
        assert versions_after == versions_before


def _db_counts(client: TestClient, wid: str) -> tuple[int, int]:
    async def _read(conn):
        async with conn.execute(
            "SELECT COUNT(*) FROM case_versions WHERE workflow_id=?", (wid,)
        ) as c1:
            vc = (await c1.fetchone())[0]
        async with conn.execute("SELECT COUNT(*) FROM snapshots WHERE workflow_id=?", (wid,)) as c2:
            sc = (await c2.fetchone())[0]
        return vc, sc

    return client.portal.call(
        lambda: (
            client.app.state.db.read_fn(_read)
            if hasattr(client.app.state.db, "read_fn")
            else _run_read(client.app.state.db, _read)
        )
    )


async def _run_read(db, fn):
    async with db.read() as conn:
        return await fn(conn)


def test_b1_transitive_ancestor_invalidation_propagates_and_never_writes_dirty_version(
    tmp_path, monkeypatch
):
    """B1: broken intermediate ancestor (pi4_track) MUST invalidate export_zv and reject 409
    with zero new case_versions/snapshots — both when pi4_track drifted and when un-drifted."""
    for scenario in (
        "drifted_deleted_handle",
        "drifted_missing_jci",
        "drifted_param_mismatch",
        "undrifted_missing_jci",
    ):
        live_shas = {
            "k4d/rig-capture-source": SRC_SHA,
            "k4d/pi4-segment-track": PI4_OLD_SHA,
            "k4d/ftgspp-export-k4d": EXPORT_SHA,
            "k4d/build-camera": CAM_SHA,
            "k4d/k4d-render": RENDER_SHA,
        }
        executed: list[dict] = []
        _install_fake_runtime(monkeypatch, live_shas, executed)

        app = create_app(db_path=tmp_path / f"hololab_{scenario}.sqlite")
        with TestClient(app) as client:
            _register_fake_node(app, tmp_path)
            wf = client.post(
                "/api/workflows",
                json={"name": f"b1-{scenario}", "graph": _graph().model_dump(mode="json")},
            ).json()
            wid = wf["workflow_id"]
            setup = _setup_two_case_base(client, wid, executed)
            base_vid = setup["base_vid"]
            case_a = setup["case_a"]

            snap_detail = client.get(f"/api/snapshots/{case_a['snapshot_id']}").json()
            pi4_job = next(j for j in snap_detail["jobs"] if j["graph_node_id"] == "pi4_track")
            pi4_jid = pi4_job["job_id"]
            pi4_hid = pi4_job["output_handles"]["tracked_segment"]

            if scenario.startswith("drifted_"):
                live_shas["k4d/pi4-segment-track"] = PI4_NEW_SHA

            if scenario == "drifted_deleted_handle":

                async def _corrupt(conn, hid=pi4_hid):
                    await conn.execute(
                        "UPDATE handles SET deleted_ts=? WHERE handle_id=?", (time.time(), hid)
                    )
            elif scenario in ("drifted_missing_jci", "undrifted_missing_jci"):

                async def _corrupt(conn, jid=pi4_jid):
                    await conn.execute("DELETE FROM job_code_identities WHERE job_id=?", (jid,))
            else:

                async def _corrupt(conn, jid=pi4_jid):
                    await conn.execute(
                        "UPDATE jobs SET params_json=? WHERE job_id=?",
                        (json.dumps({"floor_fix_x": 12.0}), jid),
                    )

            client.portal.call(lambda _app=app, _fn=_corrupt: _app.state.db.write(_fn))

            wf2 = client.post(
                "/api/workflows",
                json={
                    "workflow_id": wid,
                    "name": f"b1-{scenario}",
                    "base_updated_ts": wf["updated_ts"],
                    "graph": _graph(include_render_zv=True).model_dump(mode="json"),
                },
            ).json()

            before = _db_counts(client, wid)
            _run_node(
                client,
                wid,
                case_a["case_id"],
                "render_zv_8875",
                case_revision=case_a["revision"],
                expected_draft_updated_ts=wf2["updated_ts"],
                inherit_unrun_identities_from_version_id=base_vid,
                expect_status=409,
            )
            assert _db_counts(client, wid) == before, f"dirty rows written on {scenario}"


def test_b2_snapshot_binding_blocks_non_latest_same_version_hijack_and_toctou(
    tmp_path, monkeypatch
):
    """B2: reject non-latest snapshot, reject same-version S_old hijack, and enforce execution-time binding."""
    live_shas = {
        "k4d/rig-capture-source": SRC_SHA,
        "k4d/pi4-segment-track": PI4_OLD_SHA,
        "k4d/ftgspp-export-k4d": EXPORT_SHA,
        "k4d/build-camera": CAM_SHA,
        "k4d/k4d-render": RENDER_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "hololab_b2.sqlite")
    with TestClient(app) as client:
        _register_fake_node(app, tmp_path)
        wf = client.post(
            "/api/workflows",
            json={"name": "b2", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_two_case_base(client, wid, executed)
        base_vid = setup["base_vid"]
        case_a = setup["case_a"]
        s1 = case_a["snapshot_id"]

        # Create a newer snapshot S2 on base_vid (re-run cam_8875 -> forks S2).
        r2 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "cam_8875",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r2["attempts"][0]["state"] == "done"
        s2 = r2["attempts"][0]["snapshot_id"]
        assert s2 != s1

        live_shas["k4d/pi4-segment-track"] = PI4_NEW_SHA
        wf2 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "b2",
                "base_updated_ts": wf["updated_ts"],
                "graph": _graph(include_render_zv=True).model_dump(mode="json"),
            },
        ).json()

        # (1) Passing non-latest S1 when S2 is latest -> 409, zero new versions/snapshots.
        before = _db_counts(client, wid)
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=wf2["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
            inherit_from_snapshot_id=s1,
            expect_status=409,
        )
        assert _db_counts(client, wid) == before

        # (2) Pin once to create V_pinned (with S_pin_old), then run cam_8875 on base_vid
        # so Case A's latest snapshot is S_base_newer (on base_vid) while Case A ALSO has
        # S_pin_old on V_pinned. Re-requesting pinning from base_vid + S_base_newer MUST
        # fail closed (409) instead of letting S_pin_old hijack S_base_newer!
        r_pin = _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=wf2["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
            inherit_from_snapshot_id=s2,
        )
        assert r_pin["attempts"][0]["state"] == "done"
        v_pinned = r_pin["attempts"][0]["version_id"]

        r_back = _run_node(
            client,
            wid,
            case_a["case_id"],
            "cam_8875",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r_back["attempts"][0]["state"] == "done"
        s_base_newer = r_back["attempts"][0]["snapshot_id"]

        before_hijack = _db_counts(client, wid)
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=wf2["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
            inherit_from_snapshot_id=s_base_newer,
            expect_status=409,
        )
        assert _db_counts(client, wid) == before_hijack

        # (3) Cross-workflow warm-cache base_version_id -> 404 (Non-blocking #2).
        wf_other = client.post(
            "/api/workflows",
            json={
                "name": "other-wf",
                "graph": _graph(include_render_zv=True).model_dump(mode="json"),
            },
        ).json()
        other_wid = wf_other["workflow_id"]
        c_other = client.post(
            f"/api/workflows/{other_wid}/cases", json={"name": "c_other", "copy_from": None}
        ).json()
        _run_node(
            client,
            other_wid,
            c_other["case_id"],
            "render_zv_8875",
            case_revision=0,
            inherit_unrun_identities_from_version_id=v_pinned,
            expect_status=404,
        )


def test_b3_recipe_dependencies_hash_lock_blocks_pinning(tmp_path, monkeypatch):
    """B3: draft recipe_dependencies hash lock MUST reject pinning an older incompatible SHA."""
    live_shas = {
        "k4d/rig-capture-source": SRC_SHA,
        "k4d/pi4-segment-track": PI4_OLD_SHA,
        "k4d/ftgspp-export-k4d": EXPORT_SHA,
        "k4d/build-camera": CAM_SHA,
        "k4d/k4d-render": RENDER_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "hololab_b3.sqlite")
    with TestClient(app) as client:
        _register_fake_node(app, tmp_path)
        wf = client.post(
            "/api/workflows",
            json={"name": "b3", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_two_case_base(client, wid, executed)
        base_vid = setup["base_vid"]
        case_a = setup["case_a"]

        live_shas["k4d/pi4-segment-track"] = PI4_NEW_SHA
        g2 = _graph(include_render_zv=True)
        g2.recipe_dependencies = [
            {"name": "k4d/pi4-segment-track", "version": "0.8.0+", "hash": PI4_NEW_SHA}
        ]
        wf2 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "b3",
                "base_updated_ts": wf["updated_ts"],
                "graph": g2.model_dump(mode="json"),
            },
        ).json()

        before = _db_counts(client, wid)
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=wf2["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
            expect_status=409,
        )
        assert _db_counts(client, wid) == before


def test_b4_offline_or_timeout_not_marked_drifted_and_version_id_stable_across_live_changes(
    tmp_path, monkeypatch
):
    """B4: (1) timeout/offline on pinned group yields live_code_status='unverified' and code_drifted=False;
    (2) changing live Pi4 SHA from PI4_NEW_SHA to PI4_NEW_SHA_2 yields the EXACT SAME version_id."""
    live_shas = {
        "k4d/rig-capture-source": SRC_SHA,
        "k4d/pi4-segment-track": PI4_OLD_SHA,
        "k4d/ftgspp-export-k4d": EXPORT_SHA,
        "k4d/build-camera": CAM_SHA,
        "k4d/k4d-render": RENDER_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "hololab_b4.sqlite")
    with TestClient(app) as client:
        _register_fake_node(app, tmp_path)
        wf = client.post(
            "/api/workflows",
            json={"name": "b4", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_two_case_base(client, wid, executed)
        base_vid = setup["base_vid"]
        case_a = setup["case_a"]
        case_b = setup["case_b"]

        wf2 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "b4",
                "base_updated_ts": wf["updated_ts"],
                "graph": _graph(include_render_zv=True).model_dump(mode="json"),
            },
        ).json()

        # Simulate transient TimeoutError when probing pi4_track (even though live code did NOT drift).
        orig_capture = cases.capture_code_identities

        async def timeout_on_pi4(app_, graph_, *, required=None, preverified=None):
            if required and any(
                n.id in required and n.algorithm_name == "k4d/pi4-segment-track"
                for n in graph_.nodes
            ):
                raise TimeoutError("transient timeout")
            return await orig_capture(app_, graph_, required=required, preverified=preverified)

        monkeypatch.setattr(cases, "capture_code_identities", timeout_on_pi4)

        res_timeout = _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=wf2["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
        )
        assert res_timeout["attempts"][0]["state"] == "done"
        vid_timeout = res_timeout["attempts"][0]["version_id"]
        snap_timeout = res_timeout["attempts"][0]["snapshot_id"]
        det_timeout = client.get(f"/api/snapshots/{snap_timeout}").json()
        pi4_meta = det_timeout["case_evidence"]["pinned_upstream_identities"]["nodes"]["pi4_track"]
        assert pi4_meta["code_drifted"] is False
        assert pi4_meta["live_code_status"] == "unverified"
        assert pi4_meta["live_code_sha256"] is None
        assert pi4_meta["pinned_code_sha256"] == PI4_OLD_SHA

        # Now compute frozen_definition directly under two DIFFERENT live SHAs (SHA_A vs SHA_B)
        # on an independent fresh Case (case_b before sync — here test frozen_definition directly
        # against a second workflow with identical draft/base): version_id MUST be identical!
        monkeypatch.setattr(cases, "capture_code_identities", orig_capture)
        draft_row = client.portal.call(lambda: app.state.workflows.get_draft(wid))

        # Reset case_b's synced attempt so we can compute frozen_definition under two live SHAs.
        async def _del_sync(conn):
            await conn.execute(
                "DELETE FROM case_attempts WHERE workflow_id=? AND case_id=? AND version_id=?",
                (wid, case_b["case_id"], vid_timeout),
            )

        client.portal.call(lambda: app.state.db.write(_del_sync))

        live_shas["k4d/pi4-segment-track"] = PI4_NEW_SHA
        v_sha1 = client.portal.call(
            lambda: cases.frozen_definition(
                app,
                wid,
                draft_row,
                None,
                target="render_zv_8875",
                case_id=case_b["case_id"],
                case_revision=str(case_b["revision"]),
                case_values={"input_dir": "/data/other", "floor_fix_x": 45.0},
                inherit_unrun_identities_from_version_id=base_vid,
            )
        )
        live_shas["k4d/pi4-segment-track"] = "a" * 64
        v_sha2 = client.portal.call(
            lambda: cases.frozen_definition(
                app,
                wid,
                draft_row,
                None,
                target="render_zv_8875",
                case_id=case_b["case_id"],
                case_revision=str(case_b["revision"]),
                case_values={"input_dir": "/data/other", "floor_fix_x": 45.0},
                inherit_unrun_identities_from_version_id=base_vid,
            )
        )
        assert v_sha1.version_id == v_sha2.version_id == vid_timeout
        assert v_sha1.pinned_live_observations["pi4_track"]["live_code_sha256"] == PI4_NEW_SHA
        assert v_sha2.pinned_live_observations["pi4_track"]["live_code_sha256"] == "a" * 64
        assert v_sha1.pinned_live_observations["pi4_track"]["code_drifted"] is True
        assert v_sha2.pinned_live_observations["pi4_track"]["code_drifted"] is True


def test_b2_execution_time_toctou_and_second_hop_after_origin_deletion(tmp_path, monkeypatch):
    """Verify: (1) execution-time binding aborts if parent snapshot moves after admission;
    (2) second-hop pinning succeeds cleanly even after the original S0 snapshot was deleted."""
    live_shas = {
        "k4d/rig-capture-source": SRC_SHA,
        "k4d/pi4-segment-track": PI4_OLD_SHA,
        "k4d/ftgspp-export-k4d": EXPORT_SHA,
        "k4d/build-camera": CAM_SHA,
        "k4d/k4d-render": RENDER_SHA,
        "k4d/colmap4d-extract-single-cam": CAM_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed, include_extract=True)

    app = create_app(db_path=tmp_path / "hololab_hop2.sqlite")
    with TestClient(app) as client:
        _register_fake_node(app, tmp_path, include_extract=True)
        wf = client.post(
            "/api/workflows",
            json={"name": "hop2", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_two_case_base(client, wid, executed)
        base_vid = setup["base_vid"]
        case_a = setup["case_a"]
        s0 = case_a["snapshot_id"]

        live_shas["k4d/pi4-segment-track"] = PI4_NEW_SHA

        # Hop 1: add extract_cam, pin from base_vid (S0) -> V1 (S1).
        wf2 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "hop2",
                "base_updated_ts": wf["updated_ts"],
                "graph": _graph(include_extract_cam=True).model_dump(mode="json"),
            },
        ).json()
        r1 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "extract_cam",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=wf2["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
            inherit_from_snapshot_id=s0,
        )
        assert r1["attempts"][0]["state"] == "done", r1
        v1 = r1["attempts"][0]["version_id"]
        s1 = r1["attempts"][0]["snapshot_id"]

        # Delete origin snapshot S0 (shared jobs stay protected via S1).
        del_r = client.delete(f"/api/snapshots/{s0}")
        assert del_r.status_code == 200, del_r.text
        assert del_r.json()["jobs_removed"] == 0

        # Hop 2: add render_zv_8875, pin from V1 (S1) even though S0 is deleted -> V2 (S2).
        wf3 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "hop2",
                "base_updated_ts": wf2["updated_ts"],
                "graph": _graph(include_extract_cam=True, include_render_zv=True).model_dump(
                    mode="json"
                ),
            },
        ).json()
        r2 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "render_zv_8875",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=wf3["updated_ts"],
            inherit_unrun_identities_from_version_id=v1,
            inherit_from_snapshot_id=s1,
        )
        assert r2["attempts"][0]["state"] == "done", r2
        s2 = r2["attempts"][0]["snapshot_id"]
        det2 = client.get(f"/api/snapshots/{s2}").json()
        assert det2["code_evidence"]["pi4_track"]["code_identity"]["sha256"] == PI4_OLD_SHA
        assert (
            det2["case_evidence"]["pinned_upstream_identities"]["nodes"]["pi4_track"][
                "code_drifted"
            ]
            is True
        )

        # Execution-time TOCTOU check: invoke run_case_node directly with a batch whose
        # bound pinned_source_snapshot_id points to stale s1 while Case A has already
        # moved to s2 -> MUST fail closed and create 0 new snapshots.
        snaps_before = _db_counts(client, wid)[1]
        toctou_bid = str(uuid4())
        toctou_aid = str(uuid4())
        v2 = r2["attempts"][0]["version_id"]

        async def _seed_stale_attempt(conn):
            await conn.execute(
                "INSERT INTO case_attempts (attempt_id, workflow_id, case_id, version_id, batch_id, "
                "case_revision, values_json, state, created_ts, mode, target_node_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    toctou_aid,
                    wid,
                    case_a["case_id"],
                    v2,
                    toctou_bid,
                    str(case_a["revision"]),
                    json.dumps({"input_dir": "/data/8875", "floor_fix_x": 45.0}),
                    "running",
                    time.time(),
                    "full",
                    "render_zv_8875",
                ),
            )
            await conn.execute(
                "INSERT INTO case_batches VALUES (?,?,?,?)",
                (
                    wid,
                    toctou_bid,
                    json.dumps(["toctou-test"]),
                    json.dumps(
                        [
                            {
                                "case_id": case_a["case_id"],
                                "attempt_id": toctou_aid,
                                "version_id": v2,
                                "pinned_base_version_id": v1,
                                "pinned_source_snapshot_id": s1,
                            }
                        ]
                    ),
                ),
            )

        client.portal.call(lambda: app.state.db.write(_seed_stale_attempt))
        draft_row = client.portal.call(lambda: app.state.workflows.get_draft(wid))
        v2_def = client.portal.call(lambda: cases.frozen_definition(app, wid, draft_row, v2)).graph

        async def _noop_pub(_sid, *, created_new=True):
            return None

        try:
            client.portal.call(
                lambda: case_node_run.run_case_node(
                    app,
                    wid,
                    toctou_aid,
                    case_a["case_id"],
                    v2_def,
                    {"input_dir": "/data/8875", "floor_fix_x": 45.0},
                    "render_zv_8875",
                    _noop_pub,
                )
            )
        except ValueError as exc:
            assert s1 in str(exc)
        else:
            raise AssertionError("Expected run_case_node to reject stale bound source snapshot")
        assert _db_counts(client, wid)[1] == snaps_before
