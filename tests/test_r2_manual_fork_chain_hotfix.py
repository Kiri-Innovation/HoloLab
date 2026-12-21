"""Regression tests for R2 hotfix: cross-version manual-fork proof preservation & chain recovery."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from hololab.gateway import case_node_run, cases
from hololab.gateway.app import create_app
from hololab.gateway.case_fork_sync import build_case_inheritance_rows, manual_fork_witness
from hololab.gateway.preparation import digest, resolve_recipe
from hololab.gateway.registry import NodeSession
from hololab.gateway.workflows import VariableDeclaration, WorkflowGraph
from hololab.protocol.messages import GpuInfo, PackInventoryEntry

SRC_SHA = "a" * 64
IDX_SHA = "b" * 64
EXT_SHA = "c" * 64
REG_SHA = "d" * 64
FAN_SHA = "e" * 64
OTHER_SHA = "9" * 64


def _catalog() -> list[dict]:
    return [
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
            "manifest_hash": "m-idx",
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
            "name": "k4d/temporal-regrouping",
            "version": "0.1.0",
            "manifest_hash": "m-reg",
            "inputs": {"frames": {"tags": ["frames"]}},
            "outputs": {"timed_images": {"tags": ["timed_images"]}},
            "params": {},
        },
        {
            "name": "col4d/colmap4d-images-to-images",
            "version": "0.3.1",
            "manifest_hash": "m-fan",
            "inputs": {"timed_images": {"tags": ["timed_images"]}},
            "outputs": {"images": {"tags": ["images"]}},
            "params": {"scale": {"type": "int", "default": 1}},
        },
    ]


def _graph(*, reg_sha: str | None = REG_SHA, variable_values: dict | None = None) -> WorkflowGraph:
    return WorkflowGraph(
        variables={
            "input_rig_cap": VariableDeclaration(type="path", description="", default=""),
            "interval_start": VariableDeclaration(type="float", description="", default=None),
            "interval_end": VariableDeclaration(type="float", description="", default=None),
        },
        variable_values=variable_values
        if variable_values is not None
        else {
            "input_rig_cap": "/data/big_fov_cap",
            "interval_start": 6,
            "interval_end": 7.684,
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
                "code_identity": {"sha256": EXT_SHA},
                "position": {"x": 200, "y": 100},
            },
            {
                "id": "nmwyi7qgub",
                "kind": "algorithm",
                "algorithm_name": "k4d/temporal-regrouping",
                "algorithm_version": "0.1.0",
                "assigned_node_id": "node-1",
                "params": {},
                "code_identity": {"sha256": reg_sha} if reg_sha else None,
                "position": {"x": 400, "y": 100},
            },
            {
                "id": "nmwyi7zt3d",
                "kind": "algorithm",
                "algorithm_name": "col4d/colmap4d-images-to-images",
                "algorithm_version": "0.3.1",
                "assigned_node_id": "node-1",
                "params": {"scale": 1},
                "code_identity": {"sha256": FAN_SHA},
                "position": {"x": 600, "y": 100},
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
                "target": "nmwyi7qgub",
                "targetHandle": "frames",
            },
            {
                "id": "e4",
                "source": "nmwyi7qgub",
                "sourceHandle": "timed_images",
                "target": "nmwyi7zt3d",
                "targetHandle": "timed_images",
            },
        ],
    )


def _version_id(workflow_id: str, g: WorkflowGraph) -> str:
    d = g.model_copy(deep=True)
    d.variable_values = {}
    identity = d.model_dump(mode="json", exclude={"variable_values", "case_preview_nodes"})
    for n in identity["nodes"]:
        n["code_identity"] = (n.get("code_identity") or {}).get("sha256")
        n.pop("position", None)
        n.pop("preview_open", None)
    return digest([workflow_id, identity])


def _wait_attempt(client: TestClient, wid: str, att_id: str, timeout_s: float = 8.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        r = client.get(f"/api/workflows/{wid}/cases?all_versions=true")
        r.raise_for_status()
        for a in r.json()["attempts"]:
            if a["attempt_id"] == att_id and a["state"] not in ("queued", "running", "recovering"):
                return a
        time.sleep(0.03)
    raise AssertionError(f"Attempt {att_id} timed out")


def _install_mocks(monkeypatch, live_shas: dict[str, str], executed: list[dict]):
    catalog = _catalog()
    ports = {
        "nmwyi447n8": "capture",
        "nmxiktl7a1": "item",
        "nmwyi58br9": "frames",
        "nmwyi7qgub": "timed_images",
        "nmwyi7zt3d": "images",
    }

    async def fake_capture(app, graph, *, required=None, preverified=None):
        for n in graph.nodes:
            if n.kind == "algorithm" and (required is None or n.id in required):
                n.code_identity = {"sha256": live_shas[n.id]}

    async def fake_prepare(app, graph, *, required=None, timing_id=None, **kwargs):
        resolved = resolve_recipe(
            graph, catalog, required=required, tolerate_parameter_errors=False, parameter_mode="run"
        )
        for n in resolved.nodes:
            if n.kind == "algorithm":
                n.assigned_node_id = "node-1"
                if required is None or n.id in required:
                    n.code_identity = {"sha256": live_shas[n.id]}
        resolved.execution["prepared_nodes"] = list(required or ())
        return resolved

    async def fake_run(
        app, *, snapshot_id, graph, workflow_id, skip_graph_nodes=None, seed_outputs=None, **kwargs
    ):
        skipped = set(skip_graph_nodes or ())
        targets = [n for n in graph.nodes if n.kind == "algorithm" and n.id not in skipped]
        now = time.time()
        for target in targets:
            jid = str(uuid4())
            hid = str(uuid4())
            port = ports[target.id]

            async def write_job(conn, jid=jid, hid=hid, target=target, port=port):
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
                        now + 0.05,
                    ),
                )
                await conn.execute(
                    "INSERT INTO snapshot_jobs (snapshot_id,job_id,graph_node_id) VALUES (?,?,?)",
                    (snapshot_id, jid, target.id),
                )
                await conn.execute(
                    "INSERT INTO handles (handle_id,node_id,job_id,kind,tags_json,path,size_bytes,created_ts,output_port_name) "
                    "VALUES (?,'node-1',?,'dir','[\"out\"]',?,128,?,?)",
                    (hid, jid, f"/tmp/w/{workflow_id}/j/{jid}/{port}", now + 0.05, port),
                )
                await conn.execute(
                    "INSERT INTO job_code_identities (job_id,record_json) VALUES (?,?)",
                    (jid, json.dumps({"sha256": live_shas[target.id]})),
                )

            await app.state.db.write(write_job)
            executed.append(
                {
                    "snapshot_id": snapshot_id,
                    "target": target.id,
                    "job_id": jid,
                    "handle_id": hid,
                    "seed_outputs": dict(seed_outputs or {}),
                }
            )

    monkeypatch.setattr(cases, "capture_code_identities", fake_capture)
    monkeypatch.setattr(case_node_run, "prepare_execution", fake_prepare)
    monkeypatch.setattr(case_node_run, "validate_prepared_graph", lambda *a, **kw: None)
    monkeypatch.setattr(case_node_run, "run_snapshot", fake_run)


def _register_node(app, tmp_path):
    catalog = _catalog()
    session = NodeSession(
        node_id="node-1",
        session_id="s-1",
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
    app.state.registry.catalog_json = lambda **kw: json.loads(json.dumps(catalog))


def _seed_downgraded_chain(
    client: TestClient,
    *,
    wid: str,
    cid: str,
    v1_id: str,
    v2_id: str,
    g2: WorkflowGraph,
    values: dict,
    rev: str = "2",
    src_jci_sha: str = SRC_SHA,
    mode: str = "valid_two_hop",
    other_case_id: str | None = None,
) -> dict[str, str]:
    """Seed a deleted-origin cross-version job with a downgraded legacy manual proof chain."""
    s_orig = str(uuid4())  # v1 origin snapshot — intentionally deleted (not in snapshots)
    s_sync = str(uuid4())  # v1.5 deleted sync snapshot
    s_anchor = str(uuid4())  # v2 surviving anchor with manual-fork proof
    s_hop1 = str(uuid4())  # v2 surviving hop1 (downgraded legacy manual)
    s_hop2 = str(uuid4())  # v2 surviving hop2 (downgraded legacy manual + nmwyi58br9 job)

    j_src = str(uuid4())
    h_src = str(uuid4())
    j_idx = str(uuid4())
    h_idx = str(uuid4())
    j_ext = str(uuid4())
    h_ext = str(uuid4())
    now = time.time() - 60
    vals_json = json.dumps(values)

    snap_graph = resolve_recipe(
        g2.model_copy(deep=True),
        _catalog(),
        tolerate_parameter_errors=True,
        parameter_mode="display",
    )
    snap_json = snap_graph.model_dump_json(exclude_none=True)

    anchor_case = other_case_id if mode == "cross_case_anchor_splice" and other_case_id else cid

    anchor_witness = manual_fork_witness(
        workflow_id=wid,
        case_id=anchor_case,
        version_id=v2_id,
        source_version_id=v1_id,
        revision=rev,
        source_snapshot_id=s_sync,
        graph_node_id="nmwyi447n8",
        job_id=j_src,
        origin_snapshot_id=s_orig,
        origin_version_id=v1_id,
    )
    if mode == "tampered_anchor_manual_fork_sha":
        anchor_witness = "0" * 64

    hop1_src_snap = s_hop2 if mode == "two_node_cycle" else s_anchor
    hop1_witness = digest(
        ["manual", wid, cid, v2_id, rev, hop1_src_snap, "nmwyi447n8", j_src, s_orig]
    )
    if mode == "tampered_intermediate_manual_sha":
        hop1_witness = "1" * 64

    hop2_src_snap = s_hop2 if mode == "self_loop_cycle" else s_hop1
    hop2_witness = digest(
        ["manual", wid, cid, v2_id, rev, hop2_src_snap, "nmwyi447n8", j_src, s_orig]
    )
    if mode == "unwitnessed_single_hop":
        # Points to s_anchor, which we will seed WITHOUT a manual-fork proof (legacy manual only!)
        hop2_src_snap = s_anchor
        hop2_witness = digest(
            ["manual", wid, cid, v2_id, rev, s_anchor, "nmwyi447n8", j_src, s_orig]
        )

    async def write(conn):
        # Jobs & handles
        await conn.execute(
            "INSERT INTO jobs (job_id,workflow_id,snapshot_id,graph_node_id,algorithm_name,"
            "algorithm_version,node_id,state,params_json,input_handles_json,created_ts,updated_ts) "
            "VALUES (?,?,?,'nmwyi447n8','k4d/rig-capture-source','0.2.0','node-1','done',?,'{}',?,?)",
            (
                j_src,
                wid,
                s_orig,
                json.dumps({"capture_dir": values["input_rig_cap"]}),
                now,
                now + 1,
            ),
        )
        await conn.execute(
            "INSERT INTO handles (handle_id,node_id,job_id,kind,tags_json,path,size_bytes,created_ts,output_port_name) "
            "VALUES (?,'node-1',?,'dir','[\"capture\"]',?,128,?,'capture')",
            (h_src, j_src, f"/tmp/w/{wid}/j/{j_src}/capture", now + 1),
        )
        await conn.execute(
            "INSERT INTO job_code_identities (job_id,record_json) VALUES (?,?)",
            (j_src, json.dumps({"sha256": src_jci_sha})),
        )

        # Anchor snapshot
        await conn.execute(
            "INSERT INTO snapshots (snapshot_id,workflow_id,graph_json,created_ts,case_id) VALUES (?,?,?,?,?)",
            (s_anchor, wid, snap_json, now + 10, anchor_case),
        )
        await conn.execute(
            "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,batch_id,"
            "case_revision,values_json,snapshot_id,state,created_ts,mode,target_node_id,snapshot_published) "
            "VALUES (?,?,?,?,?,?,?,?,'done',?,'full','nmxiktl7a1',1)",
            (
                str(uuid4()),
                wid,
                anchor_case,
                v2_id,
                str(uuid4()),
                rev,
                vals_json,
                s_anchor,
                now + 10,
            ),
        )
        await conn.execute(
            "INSERT INTO snapshot_jobs (snapshot_id,job_id,graph_node_id) VALUES (?,?,'nmwyi447n8')",
            (s_anchor, j_src),
        )
        if mode == "unwitnessed_single_hop":
            # Anchor itself is ONLY a legacy manual row pointing to deleted s_sync (no manual-fork anywhere!)
            weak = digest(
                ["manual", wid, anchor_case, v2_id, rev, s_sync, "nmwyi447n8", j_src, s_orig]
            )
            await conn.execute(
                "INSERT INTO case_inherited_nodes VALUES (?,'nmwyi447n8',?,?,?,?,?,?)",
                (s_anchor, j_src, s_sync, v2_id, s_orig, v1_id, weak),
            )
        else:
            await conn.execute(
                "INSERT INTO case_inherited_nodes VALUES (?,'nmwyi447n8',?,?,?,?,?,?)",
                (s_anchor, j_src, s_sync, v1_id, s_orig, v1_id, anchor_witness),
            )

        # Hop 1 snapshot (nmxiktl7a1 ran on v2, downgraded legacy manual proof for nmwyi447n8)
        await conn.execute(
            "INSERT INTO snapshots (snapshot_id,workflow_id,graph_json,created_ts,parent_snapshot_id,case_id) "
            "VALUES (?,?,?,?,?,?)",
            (s_hop1, wid, snap_json, now + 20, s_anchor, cid),
        )
        await conn.execute(
            "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,batch_id,"
            "case_revision,values_json,snapshot_id,state,created_ts,mode,target_node_id,snapshot_published) "
            "VALUES (?,?,?,?,?,?,?,?,'done',?,'full','nmxiktl7a1',1)",
            (str(uuid4()), wid, cid, v2_id, str(uuid4()), rev, vals_json, s_hop1, now + 20),
        )
        await conn.execute(
            "INSERT INTO jobs (job_id,workflow_id,snapshot_id,graph_node_id,algorithm_name,"
            "algorithm_version,node_id,state,params_json,input_handles_json,created_ts,updated_ts) "
            "VALUES (?,?,?,'nmxiktl7a1','builtin/get-index','0.2.0','node-1','done','{\"idx\":8}','{}',?,?)",
            (j_idx, wid, s_hop1, now + 20, now + 21),
        )
        await conn.execute(
            "INSERT INTO handles (handle_id,node_id,job_id,kind,tags_json,path,size_bytes,created_ts,output_port_name) "
            "VALUES (?,'node-1',?,'dir','[\"capture\"]',?,128,?,'item')",
            (h_idx, j_idx, f"/tmp/w/{wid}/j/{j_idx}/item", now + 21),
        )
        await conn.execute(
            "INSERT INTO job_code_identities (job_id,record_json) VALUES (?,?)",
            (j_idx, json.dumps({"sha256": IDX_SHA})),
        )
        await conn.execute(
            "INSERT INTO snapshot_jobs (snapshot_id,job_id,graph_node_id) VALUES (?,?,'nmwyi447n8'), (?,?,'nmxiktl7a1')",
            (s_hop1, j_src, s_hop1, j_idx),
        )
        await conn.execute(
            "INSERT INTO case_inherited_nodes VALUES (?,'nmwyi447n8',?,?,?,?,?,?)",
            (s_hop1, j_src, hop1_src_snap, v2_id, s_orig, v1_id, hop1_witness),
        )

        # Hop 2 snapshot (nmwyi58br9 ran on v2 with float 6.0 params, downgraded legacy manual proof for nmwyi447n8)
        await conn.execute(
            "INSERT INTO snapshots (snapshot_id,workflow_id,graph_json,created_ts,parent_snapshot_id,case_id) "
            "VALUES (?,?,?,?,?,?)",
            (s_hop2, wid, snap_json, now + 30, s_hop1, cid),
        )
        await conn.execute(
            "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,batch_id,"
            "case_revision,values_json,snapshot_id,state,created_ts,mode,target_node_id,snapshot_published) "
            "VALUES (?,?,?,?,?,?,?,?,'done',?,'full','nmwyi58br9',1)",
            (str(uuid4()), wid, cid, v2_id, str(uuid4()), rev, vals_json, s_hop2, now + 30),
        )
        await conn.execute(
            "INSERT INTO jobs (job_id,workflow_id,snapshot_id,graph_node_id,algorithm_name,"
            "algorithm_version,node_id,state,params_json,input_handles_json,created_ts,updated_ts) "
            "VALUES (?,?,?,'nmwyi58br9','k4d/rig-frame-extraction','0.1.6','node-1','done',?,?,?,?)",
            (
                j_ext,
                wid,
                s_hop2,
                json.dumps({"quality": 92, "start_seconds": 6.0, "end_seconds": 7.684}),
                json.dumps({"nmwyi447n8": {"capture": h_src}}),
                now + 30,
                now + 31,
            ),
        )
        await conn.execute(
            "INSERT INTO handles (handle_id,node_id,job_id,kind,tags_json,path,size_bytes,created_ts,output_port_name) "
            "VALUES (?,'node-1',?,'dir','[\"frames\"]',?,806,?,'frames')",
            (h_ext, j_ext, f"/tmp/w/{wid}/j/{j_ext}/frames", now + 31),
        )
        await conn.execute(
            "INSERT INTO job_code_identities (job_id,record_json) VALUES (?,?)",
            (j_ext, json.dumps({"sha256": EXT_SHA})),
        )
        await conn.execute(
            "INSERT INTO snapshot_jobs (snapshot_id,job_id,graph_node_id) "
            "VALUES (?,?,'nmwyi447n8'), (?,?,'nmxiktl7a1'), (?,?,'nmwyi58br9')",
            (s_hop2, j_src, s_hop2, j_idx, s_hop2, j_ext),
        )
        idx_manual = digest(["manual", wid, cid, v2_id, rev, s_hop1, "nmxiktl7a1", j_idx, s_hop1])
        await conn.execute(
            "INSERT INTO case_inherited_nodes VALUES (?,'nmwyi447n8',?,?,?,?,?,?), (?,'nmxiktl7a1',?,?,?,?,?,?)",
            (
                s_hop2,
                j_src,
                hop2_src_snap,
                v2_id,
                s_orig,
                v1_id,
                hop2_witness,
                s_hop2,
                j_idx,
                s_hop1,
                v2_id,
                s_hop1,
                v2_id,
                idx_manual,
            ),
        )

    client.portal.call(lambda: client.app.state.db.write(write))
    return {
        "s_orig": s_orig,
        "s_anchor": s_anchor,
        "s_hop1": s_hop1,
        "s_hop2": s_hop2,
        "j_src": j_src,
        "j_ext": j_ext,
        "h_ext": h_ext,
    }


def _setup_workflow_and_case(client: TestClient, tmp_path):
    _register_node(client.app, tmp_path)
    g1 = _graph(reg_sha=None)
    g2 = _graph(reg_sha=REG_SHA)
    draft = client.portal.call(
        lambda: client.app.state.workflows.save_draft(workflow_id=None, name="HotfixWF", graph=g2)
    )
    wid = draft.workflow_id
    v1_id = _version_id(wid, g1)
    v2_id = _version_id(wid, g2)

    async def seed_versions(conn):
        for vid, g, ts in ((v1_id, g1, time.time() - 120), (v2_id, g2, time.time() - 90)):
            gd = g.model_copy(deep=True)
            gd.variable_values = {}
            await conn.execute(
                "INSERT INTO case_versions (version_id,workflow_id,definition_json,created_ts) VALUES (?,?,?,?)",
                (vid, wid, gd.model_dump_json(exclude_none=True), ts),
            )

    client.portal.call(lambda: client.app.state.db.write(seed_versions))

    # Initialize workflow Cases via GET /cases (matches R2 production schema bootstrap)
    base_cases = client.get(f"/api/workflows/{wid}/cases").json()["cases"]
    c_resp = client.post(
        f"/api/workflows/{wid}/cases",
        json={"name": "大FOV", "copy_from": base_cases[0]["case_id"]},
    )
    assert c_resp.status_code == 200, c_resp.text
    cid = c_resp.json()["case_id"]
    vals = {"input_rig_cap": "/data/big_fov_cap", "interval_start": 6, "interval_end": 7.684}
    # Bump revision twice -> revision 2 (matching production 47b02e16)
    client.put(
        f"/api/workflows/{wid}/cases/{cid}/values",
        json={"revision": 0, "values": {**vals, "interval_end": 7.0}},
    ).raise_for_status()
    p2 = client.put(
        f"/api/workflows/{wid}/cases/{cid}/values", json={"revision": 1, "values": vals}
    )
    p2.raise_for_status()
    assert p2.json()["revision"] == 2
    return wid, cid, v1_id, v2_id, g2, vals


def test_build_case_inheritance_rows_preserves_manual_fork_for_cross_version_origin():
    """Part A unit check: same-version+same-origin keeps legacy manual; cross-version origin writes manual-fork."""
    wid, cid = "wf-1", "case-1"
    v_old, v_cur = "v1", "v2"
    rows = build_case_inheritance_rows(
        workflow_id=wid,
        case_id=cid,
        version_id=v_cur,
        parent_snapshot_id="snap-parent",
        parent_version_id=v_cur,
        revision="2",
        retained={
            "cross_origin_node": ("job-1", "snap-orig-v1", v_old),
            "same_origin_node": ("job-2", "snap-parent", v_cur),
        },
        is_sync=False,
    )
    by_node = {r[0]: r for r in rows}
    expected_mf = manual_fork_witness(
        workflow_id=wid,
        case_id=cid,
        version_id=v_cur,
        source_version_id=v_cur,
        revision="2",
        source_snapshot_id="snap-parent",
        graph_node_id="cross_origin_node",
        job_id="job-1",
        origin_snapshot_id="snap-orig-v1",
        origin_version_id=v_old,
    )
    expected_legacy = digest(
        ["manual", wid, cid, v_cur, "2", "snap-parent", "same_origin_node", "job-2", "snap-parent"]
    )
    assert by_node["cross_origin_node"][6] == expected_mf
    assert by_node["same_origin_node"][6] == expected_legacy


def test_deleted_origin_downgraded_chain_recovers_self_heals_and_survives_next_hop_after_pruning(
    tmp_path, monkeypatch
):
    """Covers deleted origin + multi-hop downgraded manual chain + self-heal + next hop after pruning."""
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "true")
    executed: list[dict] = []
    live_shas = {
        "nmwyi447n8": SRC_SHA,
        "nmxiktl7a1": IDX_SHA,
        "nmwyi58br9": EXT_SHA,
        "nmwyi7qgub": REG_SHA,
        "nmwyi7zt3d": FAN_SHA,
    }
    _install_mocks(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "db.sqlite")
    with TestClient(app) as client:
        wid, cid, v1_id, v2_id, g2, vals = _setup_workflow_and_case(client, tmp_path)
        seeded = _seed_downgraded_chain(
            client, wid=wid, cid=cid, v1_id=v1_id, v2_id=v2_id, g2=g2, values=vals
        )

        # 1. Run nmwyi7qgub over the 2-hop downgraded manual chain (deleted origin 169ca302)
        r1 = client.post(
            f"/api/workflows/{wid}/cases/{cid}/nodes/nmwyi7qgub/run",
            json={"batch_id": str(uuid4()), "case_revision": 2},
        )
        assert r1.status_code == 202, r1.text
        a1 = _wait_attempt(client, wid, r1.json()["attempts"][0]["attempt_id"])
        assert a1["state"] == "done", a1
        assert a1["version_id"] == v2_id
        assert a1["inherited_nodes"] == 3  # nmwyi447n8, nmxiktl7a1, nmwyi58br9
        assert len(executed) == 1
        assert executed[0]["target"] == "nmwyi7qgub"
        assert executed[0]["seed_outputs"] == {"nmwyi58br9": {"frames": seeded["h_ext"]}}

        # Confirm Part A self-healed nmwyi447n8's new proof to manual-fork
        healed_sid = a1["snapshot_id"]
        healed_row = client.portal.call(
            lambda: (
                client.app.state.db.read_one(
                    "SELECT source_snapshot_id, source_version_id, origin_snapshot_id, origin_version_id, witness_sha256 "
                    "FROM case_inherited_nodes WHERE snapshot_id=? AND graph_node_id='nmwyi447n8'",
                    (healed_sid,),
                )
                if hasattr(client.app.state.db, "read_one")
                else None
            )
        )
        if healed_row is None:

            async def fetch_healed():
                async with (
                    client.app.state.db.read() as conn,
                    conn.execute(
                        "SELECT source_snapshot_id, source_version_id, origin_snapshot_id, origin_version_id, witness_sha256 "
                        "FROM case_inherited_nodes WHERE snapshot_id=? AND graph_node_id='nmwyi447n8'",
                        (healed_sid,),
                    ) as cur,
                ):
                    return await cur.fetchone()

            healed_row = client.portal.call(fetch_healed)
        exp_mf = manual_fork_witness(
            workflow_id=wid,
            case_id=cid,
            version_id=v2_id,
            source_version_id=v2_id,
            revision="2",
            source_snapshot_id=seeded["s_hop2"],
            graph_node_id="nmwyi447n8",
            job_id=seeded["j_src"],
            origin_snapshot_id=seeded["s_orig"],
            origin_version_id=v1_id,
        )
        assert healed_row[4] == exp_mf

        # 2. Delete ALL old intermediate snapshots (s_anchor, s_hop1, s_hop2) and run NEXT hop (nmwyi7zt3d)!
        async def prune_old_intermediates(conn):
            for sid in (seeded["s_anchor"], seeded["s_hop1"], seeded["s_hop2"]):
                await conn.execute(
                    "UPDATE case_attempts SET snapshot_id=NULL WHERE snapshot_id=?", (sid,)
                )
                await conn.execute("DELETE FROM case_inherited_nodes WHERE snapshot_id=?", (sid,))
                await conn.execute("DELETE FROM snapshot_jobs WHERE snapshot_id=?", (sid,))
                await conn.execute("DELETE FROM snapshots WHERE snapshot_id=?", (sid,))

        client.portal.call(lambda: client.app.state.db.write(prune_old_intermediates))

        executed.clear()
        r2 = client.post(
            f"/api/workflows/{wid}/cases/{cid}/nodes/nmwyi7zt3d/run",
            json={"batch_id": str(uuid4()), "case_revision": 2},
        )
        assert r2.status_code == 202, r2.text
        a2 = _wait_attempt(client, wid, r2.json()["attempts"][0]["attempt_id"])
        assert a2["state"] == "done", a2
        assert a2["inherited_nodes"] == 4  # nmwyi447n8, nmxiktl7a1, nmwyi58br9, nmwyi7qgub
        assert len(executed) == 1
        assert executed[0]["target"] == "nmwyi7zt3d"
        assert "nmwyi7qgub" in executed[0]["seed_outputs"]


@pytest.mark.parametrize(
    "attack_mode",
    [
        "unwitnessed_single_hop",
        "tampered_intermediate_manual_sha",
        "tampered_anchor_manual_fork_sha",
        "two_node_cycle",
        "self_loop_cycle",
        "cross_case_anchor_splice",
        "mismatched_code_sha_on_deleted_origin",
    ],
)
def test_forged_unwitnessed_cyclic_cross_case_and_bad_sha_chains_are_rejected(
    tmp_path, monkeypatch, attack_mode
):
    """Strict security boundaries: cycles, missing anchors, tampered SHAs, and cross-Case splices MUST fail."""
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "true")
    executed: list[dict] = []
    live_shas = {
        "nmwyi447n8": SRC_SHA,
        "nmxiktl7a1": IDX_SHA,
        "nmwyi58br9": EXT_SHA,
        "nmwyi7qgub": REG_SHA,
        "nmwyi7zt3d": FAN_SHA,
    }
    _install_mocks(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "db.sqlite")
    with TestClient(app) as client:
        wid, cid, v1_id, v2_id, g2, vals = _setup_workflow_and_case(client, tmp_path)
        other_cid = None
        if attack_mode == "cross_case_anchor_splice":
            other_cid = client.post(
                f"/api/workflows/{wid}/cases", json={"name": "OtherCase", "copy_from": cid}
            ).json()["case_id"]
        _seed_downgraded_chain(
            client,
            wid=wid,
            cid=cid,
            v1_id=v1_id,
            v2_id=v2_id,
            g2=g2,
            values=vals,
            src_jci_sha=OTHER_SHA
            if attack_mode == "mismatched_code_sha_on_deleted_origin"
            else SRC_SHA,
            mode=attack_mode,
            other_case_id=other_cid,
        )

        r = client.post(
            f"/api/workflows/{wid}/cases/{cid}/nodes/nmwyi7qgub/run",
            json={"batch_id": str(uuid4()), "case_revision": 2},
        )
        assert r.status_code == 202, r.text
        att = _wait_attempt(client, wid, r.json()["attempts"][0]["attempt_id"])
        assert att["state"] == "failed", f"Attack {attack_mode} unexpectedly succeeded: {att}"
        assert "上游节点 nmwyi58br9 的 frames 没有可用结果" in (att["error"] or "")
        assert executed == []


def test_upstream_real_change_still_invalidates_recovered_chain(tmp_path, monkeypatch):
    """Modifying input_rig_cap MUST still invalidate nmwyi447n8 and downstream nmwyi58br9 even on a valid chain."""
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "true")
    executed: list[dict] = []
    live_shas = {
        "nmwyi447n8": SRC_SHA,
        "nmxiktl7a1": IDX_SHA,
        "nmwyi58br9": EXT_SHA,
        "nmwyi7qgub": REG_SHA,
        "nmwyi7zt3d": FAN_SHA,
    }
    _install_mocks(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "db.sqlite")
    with TestClient(app) as client:
        wid, cid, v1_id, v2_id, g2, vals = _setup_workflow_and_case(client, tmp_path)
        _seed_downgraded_chain(
            client, wid=wid, cid=cid, v1_id=v1_id, v2_id=v2_id, g2=g2, values=vals
        )

        # User edits upstream capture path (input_rig_cap) -> revision 3
        p3 = client.put(
            f"/api/workflows/{wid}/cases/{cid}/values",
            json={
                "revision": 2,
                "values": {
                    **vals,
                    "input_rig_cap": "/data/big_fov_cap_MODIFIED",
                },
            },
        )
        assert p3.status_code == 200, p3.text
        assert p3.json()["revision"] == 3

        r = client.post(
            f"/api/workflows/{wid}/cases/{cid}/nodes/nmwyi7qgub/run",
            json={"batch_id": str(uuid4()), "case_revision": 3},
        )
        assert r.status_code == 202, r.text
        att = _wait_attempt(client, wid, r.json()["attempts"][0]["attempt_id"])
        assert att["state"] == "failed", att
        assert "上游节点 nmwyi58br9 的 frames 没有可用结果" in (att["error"] or "")
        assert executed == []
