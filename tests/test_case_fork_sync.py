"""End-to-end and unit tests for cross-version Case Fork inheritance and shared-canvas Case sync."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi.testclient import TestClient

from hololab.gateway import case_node_run, cases, device_bindings, snapshot_delete
from hololab.gateway.app import create_app
from hololab.gateway.case_fork_sync import (
    invalidated_nodes_between_versions,
    sync_sibling_cases_to_version,
)
from hololab.gateway.preparation import digest
from hololab.gateway.registry import NodeSession
from hololab.gateway.workflows import VariableDeclaration, WorkflowGraph, WorkflowStore
from hololab.persistence.db import open_database
from hololab.protocol.messages import GpuInfo, PackInventoryEntry

SRC_SHA = "1" * 64
FAN_SHA = "2" * 64
IDX_SHA = "3" * 64
SFM_SHA = "4" * 64


def _pipeline_catalog(*, include_sfm: bool = True) -> list[dict]:
    items = [
        {
            "name": "k4d/rig-capture-source",
            "version": "0.2.0",
            "manifest_hash": "m-src",
            "inputs": {},
            "outputs": {"capture": {"tags": ["capture"]}},
            "params": {
                "capture_dir": {"type": "path", "default": ""},
                "tag": {"type": "string", "default": "v1"},
            },
        },
        {
            "name": "col4d/colmap4d-images-to-images",
            "version": "0.3.1",
            "manifest_hash": "m-fan",
            "arrayable": True,
            "inputs": {"timed_images": {"tags": ["capture"]}},
            "outputs": {"images": {"tags": ["images"]}},
            "params": {"scale": {"type": "int", "default": 1}},
        },
        {
            "name": "builtin/get-index",
            "version": "0.1.0",
            "manifest_hash": "m-idx",
            "inputs": {"arr": {"tags": ["images"]}},
            "outputs": {"item": {"tags": ["frames"]}},
            "params": {"index": {"type": "int", "default": 0}},
        },
    ]
    if include_sfm:
        items.append(
            {
                "name": "community/colmap-sfm",
                "version": "0.5.2",
                "manifest_hash": "m-sfm",
                "inputs": {"frames": {"tags": ["frames"]}},
                "outputs": {"colmap": {"tags": ["colmap"]}},
                "params": {"quality": {"type": "int", "default": 10}},
            }
        )
    return items


def _pipeline_graph(
    *,
    sfm_sha: str | None = SFM_SHA,
    sfm_quality: int = 10,
    src_tag: str = "v1",
    variable_values: dict | None = None,
) -> WorkflowGraph:
    return WorkflowGraph(
        variables={
            "input_rig_cap": VariableDeclaration(type="path", description="", default=""),
        },
        variable_values=variable_values
        if variable_values is not None
        else {"input_rig_cap": "/data/normal_fov"},
        nodes=[
            {
                "id": "src",
                "kind": "algorithm",
                "algorithm_name": "k4d/rig-capture-source",
                "algorithm_version": "0.2.0",
                "assigned_node_id": "node-1",
                "params": {"capture_dir": "", "tag": src_tag},
                "param_bindings": {"capture_dir": "input_rig_cap"},
                "code_identity": {"sha256": SRC_SHA},
                "position": {"x": 0, "y": 0},
            },
            {
                "id": "fanout_node",
                "kind": "algorithm",
                "algorithm_name": "col4d/colmap4d-images-to-images",
                "algorithm_version": "0.3.1",
                "assigned_node_id": "node-1",
                "arrayed_toggle": True,
                "params": {"scale": 1},
                "code_identity": {"sha256": FAN_SHA},
                "position": {"x": 200, "y": 0},
            },
            {
                "id": "get_index",
                "kind": "algorithm",
                "algorithm_name": "builtin/get-index",
                "algorithm_version": "0.1.0",
                "assigned_node_id": "node-1",
                "params": {"index": 0},
                "code_identity": {"sha256": IDX_SHA},
                "position": {"x": 400, "y": 0},
            },
            {
                "id": "colmap_sfm",
                "kind": "algorithm",
                "algorithm_name": "community/colmap-sfm",
                "algorithm_version": "0.5.2",
                "assigned_node_id": "node-1",
                "params": {"quality": sfm_quality},
                "code_identity": {"sha256": sfm_sha} if sfm_sha else None,
                "position": {"x": 600, "y": 0},
            },
        ],
        edges=[
            {
                "id": "e1",
                "source": "src",
                "sourceHandle": "capture",
                "target": "fanout_node",
                "targetHandle": "timed_images",
            },
            {
                "id": "e2",
                "source": "fanout_node",
                "sourceHandle": "images",
                "target": "get_index",
                "targetHandle": "arr",
            },
            {
                "id": "e3",
                "source": "get_index",
                "sourceHandle": "item",
                "target": "colmap_sfm",
                "targetHandle": "frames",
            },
        ],
    )


def _compute_version_id(workflow_id: str, definition: WorkflowGraph) -> str:
    g = definition.model_copy(deep=True)
    g.variable_values = {}
    identity = g.model_dump(mode="json", exclude={"variable_values", "case_preview_nodes"})
    for node in identity["nodes"]:
        node["code_identity"] = (node.get("code_identity") or {}).get("sha256")
        node.pop("position", None)
        node.pop("preview_open", None)
    return digest([workflow_id, identity])


def _install_fake_execution(
    monkeypatch, live_shas: dict[str, str | None], executed_runs: list[dict]
):
    """Patch device routing, code-identity capture, preparation, and snapshot execution."""
    catalog = _pipeline_catalog(include_sfm=live_shas.get("colmap_sfm") is not None)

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
            sha = live_shas.get(node.id)
            if sha is None:
                raise ValueError(f"{node.id}: pack missing")
            node.code_identity = {"sha256": sha}

    async def fake_prepare(app, graph, *, required=None, timing_id=None, **kwargs):
        out = graph.model_copy(deep=True)
        for node in out.nodes:
            if node.kind == "algorithm":
                node.assigned_node_id = "node-1"
                sha = live_shas.get(node.id)
                if required is None or node.id in required:
                    node.code_identity = {"sha256": sha} if sha else None
        out.execution = {
            "version": 1,
            "prepared_nodes": list(required or ()),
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
            port_name = {
                "src": "capture",
                "fanout_node": "images",
                "get_index": "item",
                "colmap_sfm": "colmap",
            }[target.id]
            wired_inputs = {}
            for edge in graph.edges:
                if edge.target == target.id:
                    src_ports = (seed_outputs or {}).get(edge.source) or {}
                    if edge.sourceHandle in src_ports:
                        wired_inputs[edge.targetHandle] = src_ports[edge.sourceHandle]

            # Record real job + output handle so downstream nodes can consume it.
            async def write_job(
                conn,
                jid=jid,
                hid=hid,
                target=target,
                port_name=port_name,
                wired_inputs=wired_inputs,
            ):
                await conn.execute(
                    "INSERT INTO jobs (job_id,node_id,algorithm_name,algorithm_version,params_json,"
                    "input_handles_json,state,created_ts,updated_ts,workflow_id,snapshot_id,graph_node_id) "
                    "VALUES (?,'node-1',?,?,?,?,'done',?,?,?,?,?)",
                    (
                        jid,
                        target.algorithm_name,
                        target.algorithm_version,
                        json.dumps(target.params),
                        json.dumps(wired_inputs),
                        now,
                        now + 0.1,
                        workflow_id,
                        snapshot_id,
                        target.id,
                    ),
                )
                await conn.execute(
                    "INSERT INTO snapshot_jobs (snapshot_id,job_id,graph_node_id) VALUES (?,?,?)",
                    (snapshot_id, jid, target.id),
                )
                await conn.execute(
                    "INSERT INTO handles (handle_id,node_id,job_id,kind,tags_json,path,size_bytes,created_ts,output_port_name) "
                    "VALUES (?,'node-1',?,'dir','[\"out\"]',?,128,?,?)",
                    (hid, jid, f"/tmp/w/{workflow_id}/j/{jid}/{port_name}", now + 0.1, port_name),
                )
                sha = (target.code_identity or {}).get("sha256")
                if sha:
                    await conn.execute(
                        "INSERT INTO job_code_identities (job_id,record_json) VALUES (?,?)",
                        (jid, json.dumps({"sha256": sha})),
                    )

            await app.state.db.write(write_job)
            executed_runs.append(
                {
                    "snapshot_id": snapshot_id,
                    "target": target.id,
                    "job_id": jid,
                    "handle_id": hid,
                    "seed_outputs": dict(seed_outputs or {}),
                    "variable_values": dict(graph.variable_values),
                }
            )

    monkeypatch.setattr(device_bindings, "resolve_devices", fake_route)
    monkeypatch.setattr(cases, "capture_code_identities", fake_capture)
    monkeypatch.setattr(case_node_run, "prepare_execution", fake_prepare)
    monkeypatch.setattr(case_node_run, "validate_prepared_graph", fake_validate)
    monkeypatch.setattr(case_node_run, "run_snapshot", fake_run_snapshot)


async def _seed_upstream_run(
    app,
    *,
    workflow_id: str,
    version_id: str,
    v_old_graph: WorkflowGraph,
    case_id: str,
    revision: str,
    values: dict,
    created_ts: float,
) -> dict:
    """Seed completed src -> fanout_node(2 shards) -> get_index on v_old for one Case."""
    from hololab.gateway.preparation import resolve_recipe

    store: WorkflowStore = app.state.workflows
    raw_graph = v_old_graph.model_copy(deep=True)
    raw_graph.variable_values = dict(values)
    code_by_id = {n.id: n.code_identity for n in raw_graph.nodes}
    assigned_by_id = {n.id: n.assigned_node_id for n in raw_graph.nodes}
    case_graph = resolve_recipe(
        raw_graph,
        _pipeline_catalog(include_sfm=True),
        tolerate_parameter_errors=True,
        parameter_mode="display",
    )
    for node in case_graph.nodes:
        node.code_identity = code_by_id.get(node.id)
        node.assigned_node_id = assigned_by_id.get(node.id)

    a_idx = str(uuid4())
    j_src, j_fan, j_idx = str(uuid4()), str(uuid4()), str(uuid4())
    h_src, h_fan, h_idx = str(uuid4()), str(uuid4()), str(uuid4())

    async def write_attempt(conn):
        await conn.execute(
            "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,batch_id,"
            "case_revision,values_json,state,created_ts,mode,target_node_id,snapshot_published) "
            "VALUES (?,?,?,?,?,?,?,'done',?,'full','get_index',1)",
            (
                a_idx,
                workflow_id,
                case_id,
                version_id,
                str(uuid4()),
                revision,
                json.dumps(values),
                created_ts,
            ),
        )

    await app.state.db.write(write_attempt)
    snap = await store.create_snapshot(
        workflow_id=workflow_id, graph=case_graph, case_attempt=(a_idx, case_id)
    )

    async def write_jobs(conn):
        for jid, gnode, alg, ver, sha, port, hid, inp, shards in (
            (j_src, "src", "k4d/rig-capture-source", "0.2.0", SRC_SHA, "capture", h_src, {}, None),
            (
                j_fan,
                "fanout_node",
                "col4d/colmap4d-images-to-images",
                "0.3.1",
                FAN_SHA,
                "images",
                h_fan,
                {"timed_images": h_src},
                2,
            ),
            (
                j_idx,
                "get_index",
                "builtin/get-index",
                "0.1.0",
                IDX_SHA,
                "item",
                h_idx,
                {"arr": h_fan},
                None,
            ),
        ):
            await conn.execute(
                "INSERT INTO jobs (job_id,node_id,algorithm_name,algorithm_version,params_json,"
                "input_handles_json,state,created_ts,updated_ts,workflow_id,snapshot_id,graph_node_id,expected_shards) "
                "VALUES (?,'node-1',?,?,'{}',?,'done',?,?,?,?,?,?)",
                (
                    jid,
                    alg,
                    ver,
                    json.dumps(inp),
                    created_ts,
                    created_ts + 0.1,
                    workflow_id,
                    snap.snapshot_id,
                    gnode,
                    shards,
                ),
            )
            await conn.execute(
                "INSERT INTO snapshot_jobs (snapshot_id,job_id,graph_node_id) VALUES (?,?,?)",
                (snap.snapshot_id, jid, gnode),
            )
            await conn.execute(
                "INSERT INTO handles (handle_id,node_id,job_id,kind,tags_json,path,size_bytes,created_ts,output_port_name) "
                "VALUES (?,'node-1',?,'dir','[\"out\"]',?,100,?,?)",
                (hid, jid, f"/tmp/w/{workflow_id}/{case_id}/{gnode}/{hid}", created_ts + 0.1, port),
            )
            await conn.execute(
                "INSERT INTO job_code_identities (job_id,record_json) VALUES (?,?)",
                (jid, json.dumps({"sha256": sha})),
            )
        # Add 2 completed fan-out shard children for fanout_node.
        for s_idx in range(2):
            sjid = str(uuid4())
            shid = str(uuid4())
            await conn.execute(
                "INSERT INTO jobs (job_id,node_id,algorithm_name,algorithm_version,params_json,"
                "input_handles_json,state,created_ts,updated_ts,workflow_id,snapshot_id,graph_node_id,parent_job_id,shard_element_id) "
                "VALUES (?,'node-1','col4d/colmap4d-images-to-images','0.3.1','{}','{}','done',?,?,?,?,?,?,?)",
                (
                    sjid,
                    created_ts,
                    created_ts + 0.05,
                    workflow_id,
                    snap.snapshot_id,
                    "fanout_node",
                    j_fan,
                    f"frame_{s_idx}",
                ),
            )
            await conn.execute(
                "INSERT INTO snapshot_jobs (snapshot_id,job_id,graph_node_id) VALUES (?,?,?)",
                (snap.snapshot_id, sjid, "fanout_node"),
            )
            await conn.execute(
                "INSERT INTO handles (handle_id,node_id,job_id,kind,tags_json,path,size_bytes,created_ts,output_port_name) "
                "VALUES (?,'node-1',?,'dir','[\"out\"]',?,40,?,'images')",
                (
                    shid,
                    sjid,
                    f"/tmp/w/{workflow_id}/{case_id}/fanout_node/{h_fan}/frame_{s_idx}",
                    created_ts + 0.05,
                ),
            )

    await app.state.db.write(write_jobs)
    return {
        "attempt_id": a_idx,
        "snapshot_id": snap.snapshot_id,
        "jobs": {"src": j_src, "fanout_node": j_fan, "get_index": j_idx},
        "handles": {"src": h_src, "fanout_node": h_fan, "get_index": h_idx},
    }


def _wait_attempt_terminal(
    client: TestClient, wid: str, attempt_id: str, timeout_s: float = 5.0
) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        resp = client.get(f"/api/workflows/{wid}/cases?all_versions=true")
        resp.raise_for_status()
        for att in resp.json()["attempts"]:
            if att["attempt_id"] == attempt_id and att["state"] not in (
                "queued",
                "running",
                "recovering",
            ):
                return att
        time.sleep(0.03)
    raise AssertionError(f"Attempt {attempt_id} did not become terminal in time")


def _register_dummy_node(app, tmp_path):
    catalog = _pipeline_catalog(include_sfm=True)
    session = NodeSession(
        node_id="node-1",
        session_id="sess-1",
        node_name="Kiri4090",
        ws=SimpleNamespace(send_text=AsyncMock()),
        advertised_url=None,
        gpu=GpuInfo(),
        packs=[
            PackInventoryEntry(
                name=p["name"], version=p["version"], manifest_hash=p["manifest_hash"]
            )
            for p in catalog
        ],
        protocol_v=1,
        workspace_root=str(tmp_path),
    )
    app.state.registry._sessions["node-1"] = session
    app.state.registry.catalog_json = lambda **kwargs: json.loads(json.dumps(catalog))


def test_downstream_restore_inherits_upstream_fanout_and_auto_syncs_sibling_cases(
    tmp_path, monkeypatch
):
    """Exact user scenario:
    - V_old has colmap_sfm.code_identity=None, upstream src->fanout(2 shards)->get_index done for default & big_fov.
    - Third Case never_run has never run yet.
    - Restore colmap_sfm (None -> SFM_SHA) and run colmap_sfm on default.
    - Verify:
      1. V_new is created; default inherits its own src, fanout_node, get_index without re-running them.
      2. big_fov & never_run AUTOMATICALLY get persisted pending sync Runs pointing to the SAME V_new.
      3. Each Case has strictly isolated variables & handles (zero cross-Case leakage).
      4. Running colmap_sfm on big_fov reuses big_fov's own get_index from the synced Run.
      5. Deleting old origin snapshot preserves shared jobs & still lets default continue on V_new.
      6. Deleting a synced snapshot preserves prior snapshot & keeps old data readable.
    """
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "true")
    executed: list[dict] = []
    live_shas = {
        "src": SRC_SHA,
        "fanout_node": FAN_SHA,
        "get_index": IDX_SHA,
        "colmap_sfm": SFM_SHA,
    }
    _install_fake_execution(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "db.sqlite")
    with TestClient(app) as client:
        _register_dummy_node(client.app, tmp_path)
        v_old_graph = _pipeline_graph(
            sfm_sha=None, variable_values={"input_rig_cap": "/data/normal_fov"}
        )
        draft = client.portal.call(
            lambda: client.app.state.workflows.save_draft(
                workflow_id=None, name="K4DCamArray", graph=v_old_graph
            )
        )
        wid = draft.workflow_id
        v_old_id = _compute_version_id(wid, v_old_graph)

        # Create named sibling Cases with distinct variable values.
        r_big = client.post(
            f"/api/workflows/{wid}/cases", json={"name": "大FOV", "copy_from": "default"}
        )
        r_big.raise_for_status()
        big_id = r_big.json()["case_id"]
        r_big_val = client.put(
            f"/api/workflows/{wid}/cases/{big_id}/values",
            json={"revision": 0, "values": {"input_rig_cap": "/data/big_fov"}},
        )
        r_big_val.raise_for_status()
        big_rev = str(r_big_val.json()["revision"])

        r_never = client.post(
            f"/api/workflows/{wid}/cases", json={"name": "未运行Case", "copy_from": "default"}
        )
        r_never.raise_for_status()
        never_id = r_never.json()["case_id"]
        r_never_val = client.put(
            f"/api/workflows/{wid}/cases/{never_id}/values",
            json={"revision": 0, "values": {"input_rig_cap": "/data/never_run"}},
        )
        r_never_val.raise_for_status()

        # Seed V_old and completed upstream chains for default & big_fov.
        v_old_def = v_old_graph.model_copy(deep=True)
        v_old_def.variable_values = {}
        now = time.time() - 60
        client.portal.call(
            lambda: client.app.state.db.write(
                lambda conn: conn.execute(
                    "INSERT INTO case_versions (version_id,workflow_id,definition_json,created_ts) VALUES (?,?,?,?)",
                    (v_old_id, wid, v_old_def.model_dump_json(exclude_none=True), now),
                )
            )
        )
        default_rev = digest({"input_rig_cap": "/data/normal_fov"})
        seeded_default = client.portal.call(
            lambda: _seed_upstream_run(
                client.app,
                workflow_id=wid,
                version_id=v_old_id,
                v_old_graph=v_old_graph,
                case_id="default",
                revision=default_rev,
                values={"input_rig_cap": "/data/normal_fov"},
                created_ts=now + 1,
            )
        )
        seeded_big = client.portal.call(
            lambda: _seed_upstream_run(
                client.app,
                workflow_id=wid,
                version_id=v_old_id,
                v_old_graph=v_old_graph,
                case_id=big_id,
                revision=big_rev,
                values={"input_rig_cap": "/data/big_fov"},
                created_ts=now + 2,
            )
        )

        # 1. Run restored downstream colmap_sfm on default (version_id=None, just like Canvas UI).
        resp = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/colmap_sfm/run",
            json={"batch_id": str(uuid4()), "case_revision": default_rev},
        )
        assert resp.status_code == 202, resp.text
        att_info = resp.json()["attempts"][0]
        v_new_id = att_info["version_id"]
        assert v_new_id != v_old_id

        done_default = _wait_attempt_terminal(client, wid, att_info["attempt_id"])
        assert done_default["state"] == "done", done_default
        assert done_default["inherited_nodes"] == 3
        assert done_default["executed_nodes"] == 1
        assert len(executed) == 1
        assert executed[0]["target"] == "colmap_sfm"
        assert executed[0]["seed_outputs"] == {
            "get_index": {"item": seeded_default["handles"]["get_index"]}
        }
        assert executed[0]["variable_values"] == {"input_rig_cap": "/data/normal_fov"}

        # 2. Verify big_fov and never_run AUTOMATICALLY got persisted pending sync Runs on the EXACT SAME v_new_id!
        cases_payload = client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()
        attempts_on_vnew = {
            a["case_id"]: a for a in cases_payload["attempts"] if a["version_id"] == v_new_id
        }
        assert set(attempts_on_vnew.keys()) == {"default", big_id, never_id}

        big_sync = attempts_on_vnew[big_id]
        assert big_sync["mode"] == "sync"
        assert big_sync["state"] == "pending"
        assert big_sync["snapshot_id"] is not None
        assert big_sync["snapshot_id"] != done_default["snapshot_id"]
        assert big_sync["inherited_nodes"] == 3
        assert big_sync["executed_nodes"] == 0

        never_sync = attempts_on_vnew[never_id]
        assert never_sync["mode"] == "sync"
        assert never_sync["state"] == "pending"
        assert never_sync["snapshot_id"] is not None
        assert never_sync["inherited_nodes"] == 0
        assert never_sync["executed_nodes"] == 0

        # Check snapshot detail of big_sync: strictly big_fov's jobs & variables, zero colmap_sfm!
        big_snap_detail = client.get(f"/api/snapshots/{big_sync['snapshot_id']}").json()
        assert big_snap_detail["case_id"] == big_id
        big_snap_nodes = {
            j["graph_node_id"]: j["job_id"]
            for j in big_snap_detail["jobs"]
            if not j.get("parent_job_id")
        }
        assert big_snap_nodes == seeded_big["jobs"]
        assert "colmap_sfm" not in big_snap_nodes
        assert big_snap_detail["variable_evidence"]["local_values"] == {
            "input_rig_cap": "/data/big_fov"
        }

        # Check never_sync has zero jobs and its own variables (no leakage from default/big_fov).
        never_snap_detail = client.get(f"/api/snapshots/{never_sync['snapshot_id']}").json()
        assert never_snap_detail["case_id"] == never_id
        assert never_snap_detail["jobs"] == []
        assert never_snap_detail["variable_evidence"]["local_values"] == {
            "input_rig_cap": "/data/never_run"
        }

        # Check /runs list shows synced runs honestly as "pending".
        runs_big = client.get(
            f"/api/workflows/{wid}/runs?include_cases=true&case_id={big_id}"
        ).json()
        by_sid = {r["snapshot_id"]: r for r in runs_big}
        assert by_sid[big_sync["snapshot_id"]]["state"] == "pending"
        assert by_sid[big_sync["snapshot_id"]]["version_id"] == v_new_id

        # 3. Verify version selection fix: running an upstream node (version_id=None) picks v_new_id, NOT v_old_id!
        # First run colmap_sfm on big_fov and confirm it reuses big_fov's own get_index handle!
        resp_big_run = client.post(
            f"/api/workflows/{wid}/cases/{big_id}/nodes/colmap_sfm/run",
            json={"batch_id": str(uuid4()), "case_revision": int(big_rev)},
        )
        assert resp_big_run.status_code == 202, resp_big_run.text
        big_att = resp_big_run.json()["attempts"][0]
        assert big_att["version_id"] == v_new_id
        done_big = _wait_attempt_terminal(client, wid, big_att["attempt_id"])
        assert done_big["state"] == "done", done_big
        # Continuing unrun colmap_sfm onto the synced pending Run appends in place
        # instead of creating a duplicate Run on the same version.
        assert done_big["snapshot_id"] == big_sync["snapshot_id"]
        assert done_big["inherited_nodes"] == 3
        assert done_big["executed_nodes"] == 1
        assert executed[-1]["target"] == "colmap_sfm"
        assert executed[-1]["seed_outputs"] == {
            "get_index": {"item": seeded_big["handles"]["get_index"]}
        }
        assert executed[-1]["variable_values"] == {"input_rig_cap": "/data/big_fov"}

        # 4. Deletion safety: delete old origin snapshot for default; shared upstream jobs must survive,
        # and default must still be able to re-run colmap_sfm cleanly on V_new!
        del_old = client.portal.call(
            lambda: snapshot_delete.delete_snapshot(client.app, seeded_default["snapshot_id"])
        )
        assert del_old["state"] == "deleted"
        assert del_old["jobs_kept_shared"] >= 3

        resp_rerun = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/colmap_sfm/run",
            json={"batch_id": str(uuid4()), "case_revision": default_rev},
        )
        assert resp_rerun.status_code == 202
        done_rerun = _wait_attempt_terminal(
            client, wid, resp_rerun.json()["attempts"][0]["attempt_id"]
        )
        assert done_rerun["state"] == "done", done_rerun
        # Rerunning an already-done node Forks a new Run rather than overwriting.
        assert done_rerun["snapshot_id"] != done_default["snapshot_id"]
        assert done_rerun["inherited_nodes"] == 3

        # 5. Deleting an unexecuted synced snapshot succeeds cleanly and keeps big_fov's old snapshot readable.
        del_sync = client.portal.call(
            lambda: snapshot_delete.delete_snapshot(client.app, never_sync["snapshot_id"])
        )
        assert del_sync["state"] == "deleted"
        assert del_sync["jobs_removed"] == 0
        old_big_read = client.get(f"/api/snapshots/{seeded_big['snapshot_id']}")
        assert old_big_read.status_code == 200
        assert len(old_big_read.json()["jobs"]) >= 3


def test_downstream_param_edit_keeps_upstream_clean_in_analyze_and_inherits_on_run(
    tmp_path, monkeypatch
):
    """Editing downstream param does NOT mark upstream stale in /analyze and inherits upstream when run."""
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "true")
    executed: list[dict] = []
    live_shas = {
        "src": SRC_SHA,
        "fanout_node": FAN_SHA,
        "get_index": IDX_SHA,
        "colmap_sfm": SFM_SHA,
    }
    _install_fake_execution(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "db.sqlite")
    with TestClient(app) as client:
        _register_dummy_node(client.app, tmp_path)
        g1 = _pipeline_graph(sfm_sha=SFM_SHA, sfm_quality=10)
        draft = client.portal.call(
            lambda: client.app.state.workflows.save_draft(
                workflow_id=None, name="ParamEdit", graph=g1
            )
        )
        wid = draft.workflow_id
        v1_id = _compute_version_id(wid, g1)
        v1_def = g1.model_copy(deep=True)
        v1_def.variable_values = {}
        now = time.time() - 30
        client.portal.call(
            lambda: client.app.state.db.write(
                lambda conn: conn.execute(
                    "INSERT INTO case_versions (version_id,workflow_id,definition_json,created_ts) VALUES (?,?,?,?)",
                    (v1_id, wid, v1_def.model_dump_json(exclude_none=True), now),
                )
            )
        )
        default_rev = digest({"input_rig_cap": "/data/normal_fov"})
        seeded = client.portal.call(
            lambda: _seed_upstream_run(
                client.app,
                workflow_id=wid,
                version_id=v1_id,
                v_old_graph=g1,
                case_id="default",
                revision=default_rev,
                values={"input_rig_cap": "/data/normal_fov"},
                created_ts=now + 1,
            )
        )

        # Before editing: upstream nodes are clean (None) and untouched never-run
        # downstream colmap_sfm has empty changeReasons (no config diff).
        an_clean = client.post(
            f"/api/workflows/{wid}/analyze",
            json={"graph": g1.model_dump(mode="json"), "case_id": "default"},
        )
        assert an_clean.status_code == 200, an_clean.text
        st_clean = an_clean.json()["staleness"]
        assert st_clean["src"] is None
        assert st_clean["fanout_node"] is None
        assert st_clean["get_index"] is None
        assert st_clean["colmap_sfm"]["kind"] == "self_dirty"
        assert st_clean["colmap_sfm"]["changeReasons"] == []

        # Edit ONLY downstream colmap_sfm quality: 10 -> 25
        g2 = _pipeline_graph(sfm_sha=SFM_SHA, sfm_quality=25)
        client.portal.call(
            lambda: client.app.state.workflows.save_draft(
                workflow_id=wid, name="ParamEdit", graph=g2
            )
        )

        # /analyze with case_id="default" must keep upstream clean and mark ONLY colmap_sfm dirty!
        an = client.post(
            f"/api/workflows/{wid}/analyze",
            json={"graph": g2.model_dump(mode="json"), "case_id": "default"},
        )
        assert an.status_code == 200, an.text
        staleness = an.json()["staleness"]
        assert staleness["src"] is None
        assert staleness["fanout_node"] is None
        assert staleness["get_index"] is None
        assert staleness["colmap_sfm"]["kind"] == "self_dirty"

        # Running edited downstream colmap_sfm creates V2 and inherits all 3 upstream nodes.
        resp = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/colmap_sfm/run",
            json={"batch_id": str(uuid4()), "case_revision": default_rev},
        )
        assert resp.status_code == 202
        att = resp.json()["attempts"][0]
        assert att["version_id"] != v1_id
        done = _wait_attempt_terminal(client, wid, att["attempt_id"])
        assert done["state"] == "done", done
        assert done["inherited_nodes"] == 3
        assert executed[-1]["seed_outputs"] == {
            "get_index": {"item": seeded["handles"]["get_index"]}
        }


def test_upstream_edit_invalidates_downstream_and_blocks_stale_reuse(tmp_path, monkeypatch):
    """Editing an upstream node invalidates downstream and MUST NOT reuse stale upstream outputs."""
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "true")
    executed: list[dict] = []
    live_shas = {
        "src": SRC_SHA,
        "fanout_node": FAN_SHA,
        "get_index": IDX_SHA,
        "colmap_sfm": SFM_SHA,
    }
    _install_fake_execution(monkeypatch, live_shas, executed)

    g1 = _pipeline_graph(sfm_sha=SFM_SHA, src_tag="v1")
    g2 = _pipeline_graph(sfm_sha=SFM_SHA, src_tag="v2")
    assert invalidated_nodes_between_versions(g2, g1) == {
        "src",
        "fanout_node",
        "get_index",
        "colmap_sfm",
    }

    app = create_app(db_path=tmp_path / "db.sqlite")
    with TestClient(app) as client:
        _register_dummy_node(client.app, tmp_path)
        draft = client.portal.call(
            lambda: client.app.state.workflows.save_draft(workflow_id=None, name="UpEdit", graph=g1)
        )
        wid = draft.workflow_id
        v1_id = _compute_version_id(wid, g1)
        v1_def = g1.model_copy(deep=True)
        v1_def.variable_values = {}
        now = time.time() - 30
        client.portal.call(
            lambda: client.app.state.db.write(
                lambda conn: conn.execute(
                    "INSERT INTO case_versions (version_id,workflow_id,definition_json,created_ts) VALUES (?,?,?,?)",
                    (v1_id, wid, v1_def.model_dump_json(exclude_none=True), now),
                )
            )
        )
        default_rev = digest({"input_rig_cap": "/data/normal_fov"})
        client.portal.call(
            lambda: _seed_upstream_run(
                client.app,
                workflow_id=wid,
                version_id=v1_id,
                v_old_graph=g1,
                case_id="default",
                revision=default_rev,
                values={"input_rig_cap": "/data/normal_fov"},
                created_ts=now + 1,
            )
        )

        # Save upstream edit g2 and try running downstream colmap_sfm: MUST fail!
        client.portal.call(
            lambda: client.app.state.workflows.save_draft(workflow_id=wid, name="UpEdit", graph=g2)
        )
        resp = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/colmap_sfm/run",
            json={"batch_id": str(uuid4()), "case_revision": default_rev},
        )
        assert resp.status_code == 202
        failed = _wait_attempt_terminal(client, wid, resp.json()["attempts"][0]["attempt_id"])
        assert failed["state"] == "failed"
        assert "上游节点 get_index" in (failed["error"] or "")
        assert executed == []


def test_concurrency_and_changed_variable_revision_guards_during_sibling_sync(
    tmp_path, monkeypatch
):
    """Active sibling Case is skipped (no split-brain); changed-variable sibling gets 0 inherited jobs."""
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "true")
    executed: list[dict] = []
    live_shas = {
        "src": SRC_SHA,
        "fanout_node": FAN_SHA,
        "get_index": IDX_SHA,
        "colmap_sfm": SFM_SHA,
    }
    _install_fake_execution(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "db.sqlite")
    with TestClient(app) as client:
        _register_dummy_node(client.app, tmp_path)
        g1 = _pipeline_graph(sfm_sha=None)
        draft = client.portal.call(
            lambda: client.app.state.workflows.save_draft(workflow_id=None, name="Guards", graph=g1)
        )
        wid = draft.workflow_id
        v1_id = _compute_version_id(wid, g1)
        v1_def = g1.model_copy(deep=True)
        v1_def.variable_values = {}
        now = time.time() - 30
        client.portal.call(
            lambda: client.app.state.db.write(
                lambda conn: conn.execute(
                    "INSERT INTO case_versions (version_id,workflow_id,definition_json,created_ts) VALUES (?,?,?,?)",
                    (v1_id, wid, v1_def.model_dump_json(exclude_none=True), now),
                )
            )
        )

        # Sibling 1: active running attempt on V1
        active_id = client.post(
            f"/api/workflows/{wid}/cases", json={"name": "ActiveCase", "copy_from": "default"}
        ).json()["case_id"]
        # Sibling 2: ran at revision 0, then edited variables to revision 1
        dirty_var_id = client.post(
            f"/api/workflows/{wid}/cases", json={"name": "DirtyVarCase", "copy_from": "default"}
        ).json()["case_id"]

        default_rev = digest({"input_rig_cap": "/data/normal_fov"})
        client.portal.call(
            lambda: _seed_upstream_run(
                client.app,
                workflow_id=wid,
                version_id=v1_id,
                v_old_graph=g1,
                case_id="default",
                revision=default_rev,
                values={"input_rig_cap": "/data/normal_fov"},
                created_ts=now + 1,
            )
        )
        client.portal.call(
            lambda: _seed_upstream_run(
                client.app,
                workflow_id=wid,
                version_id=v1_id,
                v_old_graph=g1,
                case_id=dirty_var_id,
                revision="0",
                values={"input_rig_cap": "/data/normal_fov"},
                created_ts=now + 2,
            )
        )
        # Bump dirty_var_id to revision 1 with new path
        client.put(
            f"/api/workflows/{wid}/cases/{dirty_var_id}/values",
            json={"revision": 0, "values": {"input_rig_cap": "/data/changed_path"}},
        ).raise_for_status()
        # Insert an active running attempt on active_id in V1
        client.portal.call(
            lambda: client.app.state.db.write(
                lambda conn: conn.execute(
                    "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,batch_id,"
                    "case_revision,values_json,state,created_ts,mode,target_node_id,snapshot_published) "
                    "VALUES (?,?,?,?,?,?,'{}','running',?,'full','src',0)",
                    (str(uuid4()), wid, active_id, v1_id, str(uuid4()), "0", now + 3),
                )
            )
        )

        # Trigger V2 from default
        resp = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/colmap_sfm/run",
            json={"batch_id": str(uuid4()), "case_revision": default_rev},
        )
        assert resp.status_code == 202
        v2_id = resp.json()["attempts"][0]["version_id"]
        done = _wait_attempt_terminal(client, wid, resp.json()["attempts"][0]["attempt_id"])
        assert done["state"] == "done"

        atts_v2 = {
            a["case_id"]: a
            for a in client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()["attempts"]
            if a["version_id"] == v2_id
        }
        # ActiveCase was safely skipped while running on V1
        assert active_id not in atts_v2
        # DirtyVarCase got a pending sync run at revision 1 with 0 inherited old-revision jobs
        assert dirty_var_id in atts_v2
        assert atts_v2[dirty_var_id]["case_revision"] == "1"
        assert atts_v2[dirty_var_id]["inherited_nodes"] == 0
        assert atts_v2[dirty_var_id]["state"] == "pending"


def test_reuse_case_definition_prefers_newest_matching_version_avoiding_deadlock(
    tmp_path, monkeypatch
):
    """When V_old (has_snap=1, missing colmap_sfm) and V_new (has_snap=0, complete colmap_sfm)
    share the same recipe_key, running an upstream node selects V_new rather than getting stuck on V_old."""
    g_old = _pipeline_graph(sfm_sha=None)
    g_new = _pipeline_graph(sfm_sha=SFM_SHA)
    live_shas = {
        "src": SRC_SHA,
        "fanout_node": FAN_SHA,
        "get_index": IDX_SHA,
        "colmap_sfm": SFM_SHA,
    }

    async def fake_route(app, graph, *, required=None, **kwargs):
        for n in graph.nodes:
            if n.kind == "algorithm":
                n.assigned_node_id = "node-1"
        return {"revision": 0, "bindings": {"default": "node-1"}}

    async def fake_capture(app, graph, *, required=None, preverified=None):
        for n in graph.nodes:
            if n.kind == "algorithm" and (required is None or n.id in required):
                n.code_identity = {"sha256": live_shas[n.id]}

    monkeypatch.setattr(device_bindings, "resolve_devices", fake_route)
    monkeypatch.setattr(cases, "capture_code_identities", fake_capture)

    async def run():
        db = await open_database(tmp_path / "deadlock.sqlite")
        try:
            store = WorkflowStore(db)
            app = SimpleNamespace(
                state=SimpleNamespace(
                    db=db,
                    workflows=store,
                    registry=SimpleNamespace(catalog_json=lambda **kw: _pipeline_catalog()),
                )
            )
            draft = await store.save_draft(workflow_id=None, name="NoDeadlock", graph=g_new)
            wid = draft.workflow_id
            v_old = _compute_version_id(wid, g_old)
            v_new = _compute_version_id(wid, g_new)
            assert v_old != v_new

            async def seed(conn):
                for vid, g, ts in ((v_old, g_old, 100.0), (v_new, g_new, 200.0)):
                    gd = g.model_copy(deep=True)
                    gd.variable_values = {}
                    await conn.execute(
                        "INSERT INTO case_versions (version_id,workflow_id,definition_json,created_ts) VALUES (?,?,?,?)",
                        (vid, wid, gd.model_dump_json(exclude_none=True), ts),
                    )
                # V_old has a published snapshot; V_new only has a failed preflight attempt.
                await conn.execute(
                    "INSERT INTO snapshots (snapshot_id,workflow_id,graph_json,created_ts,case_id) VALUES ('s-old',?,?,'101','default')",
                    (wid, g_old.model_dump_json(exclude_none=True)),
                )
                await conn.execute(
                    "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,batch_id,"
                    "case_revision,values_json,snapshot_id,state,created_ts,mode,target_node_id,snapshot_published) "
                    "VALUES ('a-old',?,'default',?,'b1','rev0','{}','s-old','done',101,'full','get_index',1)",
                    (wid, v_old),
                )
                await conn.execute(
                    "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,batch_id,"
                    "case_revision,values_json,snapshot_id,state,created_ts,mode,target_node_id,snapshot_published) "
                    "VALUES ('a-new-fail',?,'default',?,'b2','rev0','{}',NULL,'failed',201,'full','colmap_sfm',0)",
                    (wid, v_new),
                )

            await db.write(seed)
            chosen = await cases.frozen_definition(
                app, wid, draft, None, target="get_index", case_id="default", case_revision="rev0"
            )
            assert chosen.version_id == v_new
        finally:
            await db.close()

    asyncio.run(run())


def test_case_attempt_revisions_view_compatibility(tmp_path):
    """Verify case_fork_sync works identically when production's case_attempt_revisions view exists."""

    async def run():
        db = await open_database(tmp_path / "view_compat.sqlite")
        try:
            store = WorkflowStore(db)
            g_old = _pipeline_graph(sfm_sha=None)
            g_new = _pipeline_graph(sfm_sha=SFM_SHA)
            draft = await store.save_draft(workflow_id=None, name="ViewCompat", graph=g_new)
            wid = draft.workflow_id
            v_old = _compute_version_id(wid, g_old)
            v_new = _compute_version_id(wid, g_new)

            async def create_prod_view(conn):
                await conn.execute(
                    """
                    CREATE TABLE legacy_case_migration (
                        workflow_id TEXT PRIMARY KEY,
                        case_id TEXT NOT NULL,
                        source_values_json TEXT NOT NULL,
                        source_revision TEXT NOT NULL,
                        initial_values_json TEXT NOT NULL,
                        initial_name TEXT NOT NULL
                    )
                    """
                )
                await conn.execute(
                    """
                    CREATE VIEW case_attempt_revisions AS
                    SELECT a.*, CASE WHEN m.source_revision=a.case_revision THEN '0'
                                     ELSE a.case_revision END AS lineage_revision
                    FROM case_attempts a LEFT JOIN legacy_case_migration m
                    ON m.workflow_id=a.workflow_id AND m.case_id=a.case_id
                    """
                )
                for vid, g, ts in ((v_old, g_old, 10.0), (v_new, g_new, 20.0)):
                    gd = g.model_copy(deep=True)
                    gd.variable_values = {}
                    await conn.execute(
                        "INSERT INTO case_versions (version_id,workflow_id,definition_json,created_ts) VALUES (?,?,?,?)",
                        (vid, wid, gd.model_dump_json(exclude_none=True), ts),
                    )
                await conn.execute(
                    "INSERT INTO workflow_cases (case_id,workflow_id,name,values_json,revision,created_ts) "
                    "VALUES ('big',?,'BigFOV',?,0,10.0)",
                    (wid, json.dumps({"input_rig_cap": "/data/big_fov"})),
                )

            await db.write(create_prod_view)
            app = SimpleNamespace(
                state=SimpleNamespace(
                    db=db,
                    workflows=store,
                    registry=SimpleNamespace(catalog_json=lambda **kw: _pipeline_catalog()),
                    hub=SimpleNamespace(case_snapshots={}),
                )
            )
            seeded_big = await _seed_upstream_run(
                app,
                workflow_id=wid,
                version_id=v_old,
                v_old_graph=g_old,
                case_id="big",
                revision="0",
                values={"input_rig_cap": "/data/big_fov"},
                created_ts=12.0,
            )
            synced = await sync_sibling_cases_to_version(
                app,
                workflow_id=wid,
                version_id=v_new,
                definition=g_new,
                triggering_case_id="default",
            )
            assert len(synced) == 1
            assert synced[0]["case_id"] == "big"
            assert synced[0]["version_id"] == v_new
            assert synced[0]["inherited_nodes"] == 3
            assert synced[0]["snapshot_id"] != seeded_big["snapshot_id"]
        finally:
            await db.close()

    asyncio.run(run())


def test_downstream_variable_fill_preserves_upstream_capture_while_capture_edit_invalidates(
    tmp_path, monkeypatch
):
    """Replays production case 6dd3d982 (普通FOV 60fps) through the real single-node HTTP endpoint:

    1. Case runs upstream nmwyi447n8 (bound to input_rig_cap) and sibling branch nmxiktl7a1
       at revision 1 (while interval_end is missing).
    2. Running downstream nmwyi58br9 (bound to interval_start/interval_end) fails with
       missing interval_end.
    3. User fills interval_start & interval_end via PUT /cases/{cid}/values -> revision 2
       (input_rig_cap unchanged).
    4. Running nmwyi58br9 at revision 2 MUST succeed, inheriting nmwyi447n8's capture handle
       and nmxiktl7a1 without re-running upstream!
    5. Multi-hop follow-up: running downstream_sfm after nmwyi58br9 at revision 2 succeeds.
    6. Negative guard: modifying input_rig_cap -> revision 3 MUST invalidate nmwyi447n8 and
       its downstream closure, rejecting nmwyi58br9 with missing upstream capture.
    """
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "true")
    executed: list[dict] = []
    live_shas = {
        "nmwyi447n8": SRC_SHA,
        "nmxiktl7a1": IDX_SHA,
        "nmwyi58br9": FAN_SHA,
        "downstream_sfm": SFM_SHA,
    }

    ext_catalog = [
        {
            "name": "k4d/rig-capture-source",
            "version": "0.2.0",
            "manifest_hash": "m-src",
            "inputs": {},
            "outputs": {"capture": {"tags": ["capture"]}},
            "params": {"capture_dir": {"type": "path", "default": ""}},
        },
        {
            "name": "builtin/get-index",
            "version": "0.2.0",
            "manifest_hash": "m-idx2",
            "inputs": {"arr": {"tags": ["capture"]}},
            "outputs": {"item": {"tags": ["capture"]}},
            "params": {"idx": {"type": "int", "default": 8}},
        },
        {
            "name": "k4d/rig-frame-extraction",
            "version": "0.1.6",
            "manifest_hash": "m-ext",
            "inputs": {"capture": {"tags": ["capture"]}},
            "outputs": {"frames": {"tags": ["frames"]}},
            "params": {
                "quality": {"type": "int", "default": 92},
                "start_seconds": {"type": "float", "default": None},
                "end_seconds": {"type": "float", "default": None},
            },
        },
        {
            "name": "community/colmap-sfm",
            "version": "0.5.2",
            "manifest_hash": "m-sfm",
            "inputs": {"frames": {"tags": ["frames"]}},
            "outputs": {"colmap": {"tags": ["colmap"]}},
            "params": {"quality": {"type": "int", "default": 10}},
        },
    ]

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
            sha = live_shas.get(node.id)
            if sha is None:
                raise ValueError(f"{node.id}: pack missing")
            node.code_identity = {"sha256": sha}

    port_by_node = {
        "nmwyi447n8": "capture",
        "nmxiktl7a1": "item",
        "nmwyi58br9": "frames",
        "downstream_sfm": "colmap",
    }

    async def fake_run_snapshot(
        app,
        *,
        snapshot_id,
        graph,
        workflow_id,
        skip_graph_nodes=None,
        seed_outputs=None,
        case_reuse=None,
        on_job=None,
        **_kwargs,
    ):
        skipped = set(skip_graph_nodes or ())
        targets = [n for n in graph.nodes if n.kind == "algorithm" and n.id not in skipped]
        now = time.time()
        for target in targets:
            jid = str(uuid4())
            hid = str(uuid4())
            port_name = port_by_node[target.id]

            async def write_job(conn, jid=jid, hid=hid, target=target, port_name=port_name):
                await conn.execute(
                    "INSERT INTO jobs (job_id,workflow_id,snapshot_id,graph_node_id,algorithm_name,"
                    "algorithm_version,node_id,state,params_json,input_handles_json,created_ts,updated_ts) "
                    "VALUES (?,?,?,?,?,?,'node-1','done',?,?,?,?)",
                    (
                        jid,
                        workflow_id,
                        snapshot_id,
                        target.id,
                        target.algorithm_name,
                        target.algorithm_version,
                        json.dumps(target.params or {}),
                        json.dumps(seed_outputs or {}),
                        now,
                        now + 0.1,
                    ),
                )
                await conn.execute(
                    "INSERT INTO snapshot_jobs (snapshot_id,job_id,graph_node_id) VALUES (?,?,?)",
                    (snapshot_id, jid, target.id),
                )
                await conn.execute(
                    "INSERT INTO handles (handle_id,node_id,job_id,kind,tags_json,path,size_bytes,created_ts,output_port_name) "
                    "VALUES (?,'node-1',?,'dir','[\"out\"]',?,128,?,?)",
                    (hid, jid, f"/tmp/w/{workflow_id}/j/{jid}/{port_name}", now + 0.1, port_name),
                )
                sha = (target.code_identity or {}).get("sha256")
                if sha:
                    await conn.execute(
                        "INSERT INTO job_code_identities (job_id,record_json) VALUES (?,?)",
                        (jid, json.dumps({"sha256": sha})),
                    )

            await app.state.db.write(write_job)
            executed.append(
                {
                    "snapshot_id": snapshot_id,
                    "target": target.id,
                    "job_id": jid,
                    "handle_id": hid,
                    "seed_outputs": dict(seed_outputs or {}),
                    "params": dict(target.params or {}),
                }
            )

    from hololab.gateway.preparation import resolve_recipe

    async def fake_prepare(app, graph, *, required=None, timing_id=None, **kwargs):
        resolved = resolve_recipe(
            graph,
            ext_catalog,
            required=required,
            tolerate_parameter_errors=False,
            parameter_mode="run",
        )
        for node in resolved.nodes:
            if node.kind == "algorithm":
                node.assigned_node_id = "node-1"
                sha = live_shas.get(node.id)
                if required is None or node.id in required:
                    node.code_identity = {"sha256": sha} if sha else None
        resolved.execution["prepared_nodes"] = list(required or ())
        return resolved

    monkeypatch.setattr(device_bindings, "resolve_devices", fake_route)
    monkeypatch.setattr(cases, "capture_code_identities", fake_capture)
    monkeypatch.setattr(case_node_run, "prepare_execution", fake_prepare)
    monkeypatch.setattr(case_node_run, "run_snapshot", fake_run_snapshot)
    monkeypatch.setattr(case_node_run, "validate_prepared_graph", lambda *a, **kw: None)

    app = create_app(db_path=tmp_path / "db.sqlite")
    with TestClient(app) as client:
        session = NodeSession(
            node_id="node-1",
            session_id="sess-1",
            node_name="Kiri4090",
            ws=SimpleNamespace(send_text=AsyncMock()),
            advertised_url=None,
            gpu=GpuInfo(),
            packs=[
                PackInventoryEntry(
                    name=p["name"], version=p["version"], manifest_hash=p["manifest_hash"]
                )
                for p in ext_catalog
            ],
            protocol_v=1,
            workspace_root=str(tmp_path),
        )
        client.app.state.registry._sessions["node-1"] = session
        client.app.state.registry.catalog_json = lambda **kwargs: json.loads(
            json.dumps(ext_catalog)
        )

        graph = WorkflowGraph(
            variables={
                "input_rig_cap": VariableDeclaration(type="path", description="", default=""),
                "interval_start": VariableDeclaration(type="float", description="", default=None),
                "interval_end": VariableDeclaration(type="float", description="", default=None),
            },
            variable_values={
                "input_rig_cap": "/data/normal_fov",
                "interval_start": 4.0,
                "interval_end": 5.852,
            },
            nodes=[
                {
                    "id": "nmwyi447n8",
                    "kind": "algorithm",
                    "algorithm_name": "k4d/rig-capture-source",
                    "algorithm_version": "0.2.0",
                    "assigned_node_id": "node-1",
                    "params": {"capture_dir": ""},
                    "param_bindings": {"capture_dir": "input_rig_cap"},
                    "code_identity": {"sha256": SRC_SHA},
                    "position": {"x": 0, "y": 0},
                },
                {
                    "id": "nmxiktl7a1",
                    "kind": "algorithm",
                    "algorithm_name": "builtin/get-index",
                    "algorithm_version": "0.2.0",
                    "assigned_node_id": "node-1",
                    "params": {"idx": 8},
                    "code_identity": {"sha256": IDX_SHA},
                    "position": {"x": 200, "y": -100},
                },
                {
                    "id": "nmwyi58br9",
                    "kind": "algorithm",
                    "algorithm_name": "k4d/rig-frame-extraction",
                    "algorithm_version": "0.1.6",
                    "assigned_node_id": "node-1",
                    "params": {"quality": 92},
                    "param_bindings": {
                        "start_seconds": "interval_start",
                        "end_seconds": "interval_end",
                    },
                    "code_identity": {"sha256": FAN_SHA},
                    "position": {"x": 200, "y": 100},
                },
                {
                    "id": "downstream_sfm",
                    "kind": "algorithm",
                    "algorithm_name": "community/colmap-sfm",
                    "algorithm_version": "0.5.2",
                    "assigned_node_id": "node-1",
                    "params": {"quality": 10},
                    "code_identity": {"sha256": SFM_SHA},
                    "position": {"x": 400, "y": 100},
                },
            ],
            edges=[
                {
                    "id": "e1",
                    "source": "nmwyi447n8",
                    "sourceHandle": "capture",
                    "target": "nmxiktl7a1",
                    "targetHandle": "arr",
                },
                {
                    "id": "e2",
                    "source": "nmwyi447n8",
                    "sourceHandle": "capture",
                    "target": "nmwyi58br9",
                    "targetHandle": "capture",
                },
                {
                    "id": "e3",
                    "source": "nmwyi58br9",
                    "sourceHandle": "frames",
                    "target": "downstream_sfm",
                    "targetHandle": "frames",
                },
            ],
        )

        draft = client.portal.call(
            lambda: client.app.state.workflows.save_draft(
                workflow_id=None, name="K4DCamArray-Case6dd", graph=graph
            )
        )
        wid = draft.workflow_id

        # Create Case "普通FOV 60fps" and set only input_rig_cap (missing interval_start/end) -> rev 1
        created = client.post(
            f"/api/workflows/{wid}/cases",
            json={"name": "普通FOV 60fps", "copy_from": "default"},
        )
        assert created.status_code == 200, created.text
        cid = created.json()["case_id"]
        put1 = client.put(
            f"/api/workflows/{wid}/cases/{cid}/values",
            json={"revision": 0, "values": {"input_rig_cap": "/data/capture_60fps"}},
        )
        assert put1.status_code == 200, put1.text
        assert put1.json()["revision"] == 1

        # Step 1: run upstream nmwyi447n8 at rev 1 -> done
        r1 = client.post(
            f"/api/workflows/{wid}/cases/{cid}/nodes/nmwyi447n8/run",
            json={"batch_id": str(uuid4()), "case_revision": 1},
        )
        assert r1.status_code == 202, r1.text
        a1 = _wait_attempt_terminal(client, wid, r1.json()["attempts"][0]["attempt_id"])
        assert a1["state"] == "done", a1

        # Step 2: run sibling branch nmxiktl7a1 at rev 1 -> done (inherits nmwyi447n8)
        r2 = client.post(
            f"/api/workflows/{wid}/cases/{cid}/nodes/nmxiktl7a1/run",
            json={"batch_id": str(uuid4()), "case_revision": 1},
        )
        assert r2.status_code == 202, r2.text
        a2 = _wait_attempt_terminal(client, wid, r2.json()["attempts"][0]["attempt_id"])
        assert a2["state"] == "done", a2

        # Step 3: run downstream nmwyi58br9 at rev 1 -> fails missing interval_start/interval_end
        r3 = client.post(
            f"/api/workflows/{wid}/cases/{cid}/nodes/nmwyi58br9/run",
            json={"batch_id": str(uuid4()), "case_revision": 1},
        )
        assert r3.status_code == 202, r3.text
        a3 = _wait_attempt_terminal(client, wid, r3.json()["attempts"][0]["attempt_id"])
        assert a3["state"] == "failed", a3
        assert "未提供值" in (a3["error"] or "")

        # Step 4: user fills interval_start & interval_end (input_rig_cap UNCHANGED!) -> rev 2
        put2 = client.put(
            f"/api/workflows/{wid}/cases/{cid}/values",
            json={
                "revision": 1,
                "values": {
                    "input_rig_cap": "/data/capture_60fps",
                    "interval_start": 4.0,
                    "interval_end": 6.0,
                },
            },
        )
        assert put2.status_code == 200, put2.text
        assert put2.json()["revision"] == 2

        # Verify /analyze at rev 2: nmwyi447n8 and nmxiktl7a1 stay clean (None); nmwyi58br9 has config diff.
        an2_graph = graph.model_copy(deep=True)
        an2_graph.variable_values = {
            "input_rig_cap": "/data/capture_60fps",
            "interval_start": 4.0,
            "interval_end": 6.0,
        }
        an2 = client.post(
            f"/api/workflows/{wid}/analyze",
            json={"graph": an2_graph.model_dump(mode="json"), "case_id": cid},
        )
        assert an2.status_code == 200, an2.text
        st2 = an2.json()["staleness"]
        assert st2["nmwyi447n8"] is None
        assert st2["nmxiktl7a1"] is None
        assert st2["nmwyi58br9"]["kind"] == "self_dirty"
        assert st2["nmwyi58br9"]["changeReasons"]

        # Step 5: run downstream nmwyi58br9 at rev 2 -> MUST SUCCEED reusing nmwyi447n8 capture!
        executed.clear()
        r4 = client.post(
            f"/api/workflows/{wid}/cases/{cid}/nodes/nmwyi58br9/run",
            json={"batch_id": str(uuid4()), "case_revision": 2},
        )
        assert r4.status_code == 202, r4.text
        a4 = _wait_attempt_terminal(client, wid, r4.json()["attempts"][0]["attempt_id"])
        assert a4["state"] == "done", a4
        assert a4["snapshot_id"] is not None
        assert a4["inherited_nodes"] == 2  # nmwyi447n8 + nmxiktl7a1
        assert len(executed) == 1
        assert executed[0]["target"] == "nmwyi58br9"
        assert "nmwyi447n8" in executed[0]["seed_outputs"]

        # Step 6: multi-hop follow-up: run downstream_sfm at rev 2 -> MUST SUCCEED
        executed.clear()
        r5 = client.post(
            f"/api/workflows/{wid}/cases/{cid}/nodes/downstream_sfm/run",
            json={"batch_id": str(uuid4()), "case_revision": 2},
        )
        assert r5.status_code == 202, r5.text
        a5 = _wait_attempt_terminal(client, wid, r5.json()["attempts"][0]["attempt_id"])
        assert a5["state"] == "done", a5
        # Unchanged revision-2 Continue appends downstream_sfm onto a4's Run:
        # 2 nodes inherited from rev 1 + 2 executed on rev 2 (nmwyi58br9, downstream_sfm).
        assert a5["snapshot_id"] == a4["snapshot_id"]
        assert a5["inherited_nodes"] == 2
        assert a5["executed_nodes"] == 2
        assert len(executed) == 1
        assert executed[0]["target"] == "downstream_sfm"

        # Step 7: negative guard — user modifies input_rig_cap -> rev 3
        put3 = client.put(
            f"/api/workflows/{wid}/cases/{cid}/values",
            json={
                "revision": 2,
                "values": {
                    "input_rig_cap": "/data/capture_60fps_NEW_PATH",
                    "interval_start": 4.0,
                    "interval_end": 6.0,
                },
            },
        )
        assert put3.status_code == 200, put3.text
        assert put3.json()["revision"] == 3

        # Verify /analyze at rev 3 flags nmwyi447n8 self_dirty and downstream upstream_dirty
        an3_graph = graph.model_copy(deep=True)
        an3_graph.variable_values = {
            "input_rig_cap": "/data/capture_60fps_NEW_PATH",
            "interval_start": 4.0,
            "interval_end": 6.0,
        }
        an3 = client.post(
            f"/api/workflows/{wid}/analyze",
            json={"graph": an3_graph.model_dump(mode="json"), "case_id": cid},
        )
        assert an3.status_code == 200, an3.text
        st3 = an3.json()["staleness"]
        assert st3["nmwyi447n8"]["kind"] == "self_dirty"
        assert st3["nmxiktl7a1"]["kind"] == "upstream_dirty"
        assert st3["nmwyi58br9"]["kind"] == "upstream_dirty"

        # Trying to run nmwyi58br9 at rev 3 MUST FAIL (old capture invalidated!)
        executed.clear()
        r6 = client.post(
            f"/api/workflows/{wid}/cases/{cid}/nodes/nmwyi58br9/run",
            json={"batch_id": str(uuid4()), "case_revision": 3},
        )
        assert r6.status_code == 202, r6.text
        a6 = _wait_attempt_terminal(client, wid, r6.json()["attempts"][0]["attempt_id"])
        assert a6["state"] == "failed", a6
        assert "上游节点 nmwyi447n8 的 capture 没有可用结果" in (a6["error"] or "")
        assert executed == []


def test_variable_rename_and_literal_equivalence_do_not_invalidate_node():
    """Pre-Cases node identity: renaming a variable or replacing it with the same literal
    must NOT invalidate a node whose effective resolved params, version, SHA, and inputs match."""
    from hololab.gateway.case_fork_sync import invalidated_nodes_between_states

    g_parent = WorkflowGraph(
        variables={
            "input_rig_cap": VariableDeclaration(type="path", description="old", default=""),
            "unrelated_var": VariableDeclaration(type="int", description="", default=1),
        },
        nodes=[
            {
                "id": "src",
                "kind": "algorithm",
                "algorithm_name": "k4d/rig-capture-source",
                "algorithm_version": "0.2.0",
                "assigned_node_id": "node-1",
                "params": {"capture_dir": ""},
                "param_bindings": {"capture_dir": "input_rig_cap"},
                "code_identity": {"sha256": SRC_SHA},
                "position": {"x": 0, "y": 0},
            },
            {
                "id": "downstream",
                "kind": "algorithm",
                "algorithm_name": "community/colmap-sfm",
                "algorithm_version": "0.5.2",
                "assigned_node_id": "node-1",
                "params": {"quality": 10},
                "code_identity": {"sha256": SFM_SHA},
                "position": {"x": 200, "y": 0},
            },
        ],
        edges=[
            {
                "id": "e1",
                "source": "src",
                "sourceHandle": "capture",
                "target": "downstream",
                "targetHandle": "frames",
            }
        ],
    )

    # 1. Variable renamed (input_rig_cap -> rig_path) AND unrelated variable changed,
    #    but resolved capture_dir is identical -> 0 invalidated nodes!
    g_renamed = g_parent.model_copy(deep=True)
    g_renamed.variables = {
        "rig_path": VariableDeclaration(type="path", description="renamed", default=""),
        "unrelated_var": VariableDeclaration(type="int", description="", default=999),
    }
    g_renamed.nodes[0].param_bindings = {"capture_dir": "rig_path"}
    inv_renamed = invalidated_nodes_between_states(
        g_renamed,
        {"rig_path": "/data/cap_60fps", "unrelated_var": 42},
        g_parent,
        {"input_rig_cap": "/data/cap_60fps", "unrelated_var": 1},
    )
    assert inv_renamed == set()

    # 2. Variable unbound and replaced with the exact same literal -> 0 invalidated nodes!
    g_literal = g_parent.model_copy(deep=True)
    g_literal.variables = {}
    g_literal.nodes[0].param_bindings = {}
    g_literal.nodes[0].params = {"capture_dir": "/data/cap_60fps"}
    inv_literal = invalidated_nodes_between_states(
        g_literal,
        {},
        g_parent,
        {"input_rig_cap": "/data/cap_60fps"},
    )
    assert inv_literal == set()

    # 3. Same variable name, DIFFERENT resolved value -> src + downstream invalidated!
    inv_changed = invalidated_nodes_between_states(
        g_parent,
        {"input_rig_cap": "/data/cap_other"},
        g_parent,
        {"input_rig_cap": "/data/cap_60fps"},
    )
    assert inv_changed == {"src", "downstream"}
