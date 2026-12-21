"""Isolated unit and REST/execution integration tests for HoloLab Wire Portals."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from hololab.gateway.app import create_app
from hololab.gateway.case_fork_sync import invalidated_nodes_between_states
from hololab.gateway.handles import Handle
from hololab.gateway.jobs import JobState
from hololab.gateway.portals import rename_portal_in
from hololab.gateway.preparation import changed_nodes
from hololab.gateway.registry import NodeSession
from hololab.gateway.workflows import (
    VariableDeclaration,
    WorkflowGraph,
    packs_by_key_from_catalog,
    validate_snapshot,
)
from hololab.protocol.messages import GpuInfo, PackInventoryEntry

SHA_SRC = "a" * 64
SHA_SRC_ALT = "b" * 64
SHA_CONS_A = "c" * 64
SHA_CONS_B = "d" * 64
SHA_POST = "e" * 64


def _portal_catalog() -> list[dict]:
    return [
        {
            "name": "test/img-cam-src",
            "version": "0.1.0",
            "manifest_hash": "m-src",
            "inputs": {},
            "outputs": {"frames": {"tags": ["image"], "arrayed": True, "dim_labels": ["cam"]}},
            "params": {"seed": {"type": "int", "default": 1}},
        },
        {
            "name": "test/img-cam-src-alt",
            "version": "0.1.0",
            "manifest_hash": "m-src-alt",
            "inputs": {},
            "outputs": {"frames": {"tags": ["image"], "arrayed": True, "dim_labels": ["cam"]}},
            "params": {"seed": {"type": "int", "default": 2}},
        },
        {
            "name": "test/cam-consumer-a",
            "version": "0.1.0",
            "manifest_hash": "m-cons-a",
            "inputs": {
                "frames": {
                    "tags": ["image"],
                    "arrayed": True,
                    "dim_labels": ["cam"],
                    "require_axis_label_match": True,
                    "required": True,
                }
            },
            "outputs": {"out": {"tags": ["colmap-cams"]}},
            "params": {"tag": {"type": "string", "default": "a"}},
        },
        {
            "name": "test/cam-consumer-b",
            "version": "0.1.0",
            "manifest_hash": "m-cons-b",
            "inputs": {
                "frames": {
                    "tags": ["image"],
                    "arrayed": True,
                    "dim_labels": ["cam"],
                    "require_axis_label_match": True,
                    "required": True,
                }
            },
            "outputs": {"out": {"tags": ["text"]}},
            "params": {"tag": {"type": "string", "default": "b"}},
        },
        {
            "name": "test/post-cams",
            "version": "0.1.0",
            "manifest_hash": "m-post",
            "inputs": {"cams": {"tags": ["colmap-cams"], "required": True}},
            "outputs": {"report": {"tags": ["text"]}},
            "params": {},
        },
    ]


def _install_mock_node(
    app, tmp_path: Path, catalog: list[dict], monkeypatch, *, case_reuse: bool = False
):
    sha_map = {
        ("test/img-cam-src", "0.1.0"): SHA_SRC,
        ("test/img-cam-src-alt", "0.1.0"): SHA_SRC_ALT,
        ("test/cam-consumer-a", "0.1.0"): SHA_CONS_A,
        ("test/cam-consumer-b", "0.1.0"): SHA_CONS_B,
        ("test/post-cams", "0.1.0"): SHA_POST,
    }
    packs_by_key = {(p["name"], p["version"]): p for p in catalog}
    pack_entries = [
        PackInventoryEntry(
            name=p["name"],
            version=p["version"],
            manifest_hash=p["manifest_hash"],
            code_sha256=sha_map[(p["name"], p["version"])],
        )
        for p in catalog
    ]
    full_catalog = [
        {**p, "node_ids": ["node-1"], "code_sha256": sha_map[(p["name"], p["version"])]}
        for p in catalog
    ]

    def fake_catalog_json(*, keys=None):
        if keys is None:
            return list(full_catalog)
        return [p for p in full_catalog if (p["name"], p["version"]) in keys]

    async def fake_catalog_projection(*, keys=None):
        return fake_catalog_json(keys=keys)

    monkeypatch.setattr(app.state.registry, "catalog_json", fake_catalog_json)
    monkeypatch.setattr(app.state.registry, "catalog_projection", fake_catalog_projection)

    ws = AsyncMock()
    executed_jobs: list[dict] = []
    bg_tasks: set[asyncio.Task] = set()

    async def fake_send(raw_text: str):
        frame = json.loads(raw_text)
        kind = frame.get("kind")
        payload = frame.get("payload", {})
        if kind == "code_identity_req":
            req_id = payload["req_id"]
            key = (payload["algorithm_name"], payload["algorithm_version"])
            sha = sha_map[key]
            fut = app.state.pending_code_identities.get(req_id)
            if fut and not fut.done():
                fut.set_result(
                    {
                        "record": {
                            "format": "scoped-v1",
                            "sha256": sha,
                            "controls": {},
                            "manifest": {"normalized": {"case_reuse": case_reuse}},
                            "environment": {
                                "status": "satisfied",
                                "environment_fingerprint": "mock-env-fp",
                                "package_sources": {},
                            },
                        }
                    }
                )
        elif kind == "case_data_identity_req":
            req_id = payload["req_id"]
            paths = payload.get("paths") or []
            fut = app.state.pending_case_data_identities.get(req_id)
            if fut and not fut.done():
                fut.set_result(
                    {"identities": {p: {"kind": "dir", "sha256": f"fp:{p}"} for p in paths}}
                )
        elif kind == "job_assign":
            job_id = payload["job_id"]
            alg = (payload["algorithm_name"], payload["algorithm_version"])
            executed_jobs.append(
                {
                    "job_id": job_id,
                    "algorithm_name": alg[0],
                    "input_handles": dict(payload.get("input_handles") or {}),
                    "params": dict(payload.get("params") or {}),
                }
            )
            pack = packs_by_key[alg]

            async def finish_job():
                job = await app.state.jobs_store.get(job_id)
                assert job is not None
                out_handles = {}
                for port_name, port_spec in pack["outputs"].items():
                    hid = str(uuid4())
                    out_dir = tmp_path / "artifacts" / job_id / port_name
                    out_dir.mkdir(parents=True, exist_ok=True)
                    (out_dir / ".hololab-done").write_text("ok")
                    await app.state.handles.register(
                        Handle(
                            handle_id=hid,
                            job_id=job_id,
                            node_id="node-1",
                            path=str(out_dir),
                            storage=port_spec.get("storage", "dir"),
                            tags=list(port_spec.get("tags", ["any"])),
                            output_port_name=port_name,
                        )
                    )
                    out_handles[port_name] = hid
                job.state = JobState.DONE
                job.output_handles = out_handles
                await app.state.jobs_store.update(
                    job, "transition:done", json.dumps({"output_handles": out_handles})
                )

            task = asyncio.create_task(finish_job())
            bg_tasks.add(task)
            task.add_done_callback(bg_tasks.discard)

    ws.send_text = AsyncMock(side_effect=fake_send)
    session = NodeSession(
        node_id="node-1",
        session_id="sess-1",
        node_name="mock-node",
        ws=ws,
        gpu=GpuInfo(count=0),
        packs=pack_entries,
        connected_ts=time.time(),
        advertised_url="http://127.0.0.1:0",
        protocol_v=1,
        workspace_root=str(tmp_path / "artifacts"),
        content_identity=True,
        environment_checks=True,
        case_data_identity=case_reuse,
    )
    app.state.registry._sessions["node-1"] = session
    app.state.gateway_started_ts = 0.0
    return executed_jobs


def _poll_batch(client: TestClient, workflow_id: str, batch_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"/api/workflows/{workflow_id}/cases/batches/{batch_id}")
        resp.raise_for_status()
        body = resp.json()
        if all(a["state"] not in ("queued", "running", "recovering") for a in body["attempts"]):
            return body
        time.sleep(0.05)
    raise TimeoutError(f"batch {batch_id} did not finish")


def _portal_in(nid: str, x: float = 300, y: float = 0) -> dict:
    return {
        "id": nid,
        "kind": "intrinsic",
        "operation": "portal-in",
        "algorithm_name": "@builtin/portal-in",
        "algorithm_version": "1",
        "position": {"x": x, "y": y},
        "params": {},
    }


def _portal_out(nid: str, portal_id: str, x: float = 800, y: float = 0) -> dict:
    return {
        "id": nid,
        "kind": "intrinsic",
        "operation": "portal-out",
        "algorithm_name": "@builtin/portal-out",
        "algorithm_version": "1",
        "position": {"x": x, "y": y},
        "params": {"portal_id": portal_id},
    }


# ---------------------------------------------------------------------------
# 1. Validation: types, arrays, axes, cycles, invalid refs, disconnected draft
# ---------------------------------------------------------------------------


def test_portal_validation_types_axes_cycles_and_refs():
    catalog = [
        *_portal_catalog(),
        {
            "name": "test/frame-consumer",
            "version": "0.1.0",
            "inputs": {
                "frames": {
                    "tags": ["image"],
                    "arrayed": True,
                    "dim_labels": ["frame"],
                    "require_axis_label_match": True,
                    "required": True,
                }
            },
            "outputs": {"out": {"tags": ["text"]}},
            "params": {},
        },
        {
            "name": "test/scalar-img-consumer",
            "version": "0.1.0",
            "inputs": {"img": {"tags": ["image"], "arrayed": False, "required": True}},
            "outputs": {"out": {"tags": ["text"]}},
            "params": {},
        },
        {
            "name": "test/pc-consumer",
            "version": "0.1.0",
            "inputs": {"pc": {"tags": ["point-cloud"], "arrayed": False, "required": True}},
            "outputs": {"out": {"tags": ["text"]}},
            "params": {},
        },
    ]
    packs = packs_by_key_from_catalog(catalog)
    offered = {"node-1": {(p["name"], p["version"]) for p in catalog}}

    # Valid 1-to-2 matching image[cam]
    valid_graph = WorkflowGraph.model_validate(
        {
            "nodes": [
                {
                    "id": "src",
                    "kind": "algorithm",
                    "algorithm_name": "test/img-cam-src",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {},
                },
                _portal_in("cams_in"),
                _portal_out("cams_out_1", "cams_in"),
                _portal_out("cams_out_2", "cams_in"),
                {
                    "id": "ca",
                    "kind": "algorithm",
                    "algorithm_name": "test/cam-consumer-a",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {},
                },
                {
                    "id": "cb",
                    "kind": "algorithm",
                    "algorithm_name": "test/cam-consumer-b",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {},
                },
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "src",
                    "sourceHandle": "frames",
                    "target": "cams_in",
                    "targetHandle": "in",
                },
                {
                    "id": "e2",
                    "source": "cams_out_1",
                    "sourceHandle": "out",
                    "target": "ca",
                    "targetHandle": "frames",
                },
                {
                    "id": "e3",
                    "source": "cams_out_2",
                    "sourceHandle": "out",
                    "target": "cb",
                    "targetHandle": "frames",
                },
            ],
        }
    )
    assert (
        validate_snapshot(
            valid_graph,
            packs_by_key=packs,
            online_node_ids={"node-1"},
            packs_offered_by_node=offered,
        )
        == []
    )

    # Axis label mismatch (image[cam] -> image[frame]) must be rejected!
    axis_bad = WorkflowGraph.model_validate(
        {
            "nodes": [
                {
                    "id": "src",
                    "kind": "algorithm",
                    "algorithm_name": "test/img-cam-src",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {},
                },
                _portal_in("p_in"),
                _portal_out("p_out", "p_in"),
                {
                    "id": "bad_axis",
                    "kind": "algorithm",
                    "algorithm_name": "test/frame-consumer",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {},
                },
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "src",
                    "sourceHandle": "frames",
                    "target": "p_in",
                    "targetHandle": "in",
                },
                {
                    "id": "e2",
                    "source": "p_out",
                    "sourceHandle": "out",
                    "target": "bad_axis",
                    "targetHandle": "frames",
                },
            ],
        }
    )
    axis_issues = validate_snapshot(
        axis_bad, packs_by_key=packs, online_node_ids={"node-1"}, packs_offered_by_node=offered
    )
    assert any(i.where == "edge:e2" and "mismatch" in i.message for i in axis_issues)

    # Cardinality mismatch (arrayed image -> scalar image) rejected!
    card_bad = WorkflowGraph.model_validate(
        {
            "nodes": [
                {
                    "id": "src",
                    "kind": "algorithm",
                    "algorithm_name": "test/img-cam-src",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {},
                },
                _portal_in("p_in"),
                _portal_out("p_out", "p_in"),
                {
                    "id": "bad_card",
                    "kind": "algorithm",
                    "algorithm_name": "test/scalar-img-consumer",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {},
                },
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "src",
                    "sourceHandle": "frames",
                    "target": "p_in",
                    "targetHandle": "in",
                },
                {
                    "id": "e2",
                    "source": "p_out",
                    "sourceHandle": "out",
                    "target": "bad_card",
                    "targetHandle": "img",
                },
            ],
        }
    )
    card_issues = validate_snapshot(
        card_bad, packs_by_key=packs, online_node_ids={"node-1"}, packs_offered_by_node=offered
    )
    assert any(i.where == "edge:e2" and "cardinality" in i.message for i in card_issues)

    # Tag mismatch (image -> point-cloud) rejected!
    tag_bad = WorkflowGraph.model_validate(
        {
            "nodes": [
                {
                    "id": "src",
                    "kind": "algorithm",
                    "algorithm_name": "test/img-cam-src",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {},
                },
                _portal_in("p_in"),
                _portal_out("p_out", "p_in"),
                {
                    "id": "bad_tag",
                    "kind": "algorithm",
                    "algorithm_name": "test/pc-consumer",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {},
                },
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "src",
                    "sourceHandle": "frames",
                    "target": "p_in",
                    "targetHandle": "in",
                },
                {
                    "id": "e2",
                    "source": "p_out",
                    "sourceHandle": "out",
                    "target": "bad_tag",
                    "targetHandle": "pc",
                },
            ],
        }
    )
    tag_issues = validate_snapshot(
        tag_bad, packs_by_key=packs, online_node_ids={"node-1"}, packs_offered_by_node=offered
    )
    assert any(i.where == "edge:e2" for i in tag_issues)

    # Cycle through portal (consumer -> portal_in ~> portal_out -> consumer) rejected!
    cycle_graph = WorkflowGraph.model_validate(
        {
            "nodes": [
                {
                    "id": "ca",
                    "kind": "algorithm",
                    "algorithm_name": "test/cam-consumer-a",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {},
                },
                _portal_in("p_loop"),
                _portal_out("p_loop_out", "p_loop"),
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "ca",
                    "sourceHandle": "out",
                    "target": "p_loop",
                    "targetHandle": "in",
                },
                {
                    "id": "e2",
                    "source": "p_loop_out",
                    "sourceHandle": "out",
                    "target": "ca",
                    "targetHandle": "frames",
                },
            ],
        }
    )
    cycle_issues = validate_snapshot(
        cycle_graph, packs_by_key=packs, online_node_ids={"node-1"}, packs_offered_by_node=offered
    )
    assert any(i.where == "graph" and "cycle" in i.message for i in cycle_issues)

    # Invalid portal reference (missing ID & non-portal-in node) rejected!
    invalid_ref = WorkflowGraph.model_validate(
        {
            "nodes": [
                {
                    "id": "src",
                    "kind": "algorithm",
                    "algorithm_name": "test/img-cam-src",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {},
                },
                _portal_out("p_bad_missing", "does_not_exist"),
                _portal_out("p_bad_wrong_kind", "src"),
            ],
            "edges": [],
        }
    )
    ref_issues = validate_snapshot(
        invalid_ref, packs_by_key=packs, online_node_ids={"node-1"}, packs_offered_by_node=offered
    )
    assert any(i.where == "node:p_bad_missing" and "不存在" in i.message for i in ref_issues)
    assert any(
        i.where == "node:p_bad_wrong_kind" and "不是传送门入口" in i.message for i in ref_issues
    )

    # Disconnected portal-in feeding an active consumer via portal-out rejected at run time!
    unwired_active = WorkflowGraph.model_validate(
        {
            "nodes": [
                _portal_in("p_empty"),
                _portal_out("p_out", "p_empty"),
                {
                    "id": "ca",
                    "kind": "algorithm",
                    "algorithm_name": "test/cam-consumer-a",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {},
                },
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "p_out",
                    "sourceHandle": "out",
                    "target": "ca",
                    "targetHandle": "frames",
                },
            ],
        }
    )
    unwired_issues = validate_snapshot(
        unwired_active,
        packs_by_key=packs,
        online_node_ids={"node-1"},
        packs_offered_by_node=offered,
    )
    assert any(i.where == "node:p_empty" and "未连接" in i.message for i in unwired_issues)


# ---------------------------------------------------------------------------
# 2. Atomic rename, conflict validation, and semantic cache invariance
# ---------------------------------------------------------------------------


def test_portal_rename_and_cache_invariance():
    direct = WorkflowGraph.model_validate(
        {
            "nodes": [
                {
                    "id": "src_a",
                    "kind": "algorithm",
                    "algorithm_name": "test/img-cam-src",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {"seed": 1},
                },
                {
                    "id": "src_b",
                    "kind": "algorithm",
                    "algorithm_name": "test/img-cam-src-alt",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {"seed": 2},
                },
                {
                    "id": "ca",
                    "kind": "algorithm",
                    "algorithm_name": "test/cam-consumer-a",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {"tag": "a"},
                },
                {
                    "id": "post",
                    "kind": "algorithm",
                    "algorithm_name": "test/post-cams",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {},
                },
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "src_a",
                    "sourceHandle": "frames",
                    "target": "ca",
                    "targetHandle": "frames",
                },
                {
                    "id": "e2",
                    "source": "ca",
                    "sourceHandle": "out",
                    "target": "post",
                    "targetHandle": "cams",
                },
            ],
        }
    )

    via_portal = WorkflowGraph.model_validate(
        {
            "nodes": [
                *direct.model_dump()["nodes"],
                _portal_in("p_cams"),
                _portal_out("p_cams_out_1", "p_cams"),
                _portal_out("p_cams_out_2", "p_cams"),
            ],
            "edges": [
                {
                    "id": "e_in",
                    "source": "src_a",
                    "sourceHandle": "frames",
                    "target": "p_cams",
                    "targetHandle": "in",
                },
                {
                    "id": "e_out1",
                    "source": "p_cams_out_1",
                    "sourceHandle": "out",
                    "target": "ca",
                    "targetHandle": "frames",
                },
                {
                    "id": "e2",
                    "source": "ca",
                    "sourceHandle": "out",
                    "target": "post",
                    "targetHandle": "cams",
                },
            ],
        }
    )

    # Direct -> equivalent portal rewiring MUST NOT invalidate ca or post!
    assert changed_nodes(via_portal, direct) == set()
    assert invalidated_nodes_between_states(via_portal, {}, direct, {}) == set()

    # Atomic rename of portal-in real node ID updates edge + ALL outputs!
    renamed = rename_portal_in(via_portal, "p_cams", "rig_cams_input")
    assert any(n.id == "rig_cams_input" for n in renamed.nodes)
    assert all(n.id != "p_cams" for n in renamed.nodes)
    assert next(e for e in renamed.edges if e.id == "e_in").target == "rig_cams_input"
    assert (
        next(n for n in renamed.nodes if n.id == "p_cams_out_1").params["portal_id"]
        == "rig_cams_input"
    )
    assert (
        next(n for n in renamed.nodes if n.id == "p_cams_out_2").params["portal_id"]
        == "rig_cams_input"
    )

    # Renaming portal-in MUST NOT invalidate ca or post!
    assert changed_nodes(renamed, via_portal) == set()
    assert invalidated_nodes_between_states(renamed, {}, via_portal, {}) == set()
    assert changed_nodes(renamed, direct) == set()

    # Conflict & invalid ID checks
    with pytest.raises(ValueError, match="已存在"):
        rename_portal_in(renamed, "rig_cams_input", "src_a")
    with pytest.raises(ValueError, match="不能为空"):
        rename_portal_in(renamed, "rig_cams_input", "")
    with pytest.raises(ValueError, match="空格"):
        rename_portal_in(renamed, "rig_cams_input", "bad name")
    with pytest.raises(ValueError, match="'/'"):
        rename_portal_in(renamed, "rig_cams_input", "bad/name")

    # Switching actual upstream source from src_a to src_b MUST invalidate ca and post!
    switched = renamed.model_copy(deep=True)
    for e in switched.edges:
        if e.id == "e_in":
            e.source = "src_b"
    assert changed_nodes(switched, renamed) == {"ca"}
    assert invalidated_nodes_between_states(switched, {}, renamed, {}) == {"ca", "post"}


# ---------------------------------------------------------------------------
# 3. End-to-end isolated Gateway REST + Execution + Rename + Single-Delete + Analyze
# ---------------------------------------------------------------------------


def test_portal_end_to_end_execution_rename_delete_and_agent_api(tmp_path: Path, monkeypatch):
    app = create_app(db_path=tmp_path / "gw.db")
    catalog = _portal_catalog()

    with TestClient(app) as client:
        executed_jobs = _install_mock_node(app, tmp_path, catalog, monkeypatch, case_reuse=True)

        # 1) Save disconnected draft portals (must succeed!)
        draft_unwired = {
            "nodes": [
                {
                    "id": "src",
                    "kind": "algorithm",
                    "algorithm_name": "test/img-cam-src",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {"seed": 1},
                },
                _portal_in("cams_in"),
                _portal_out("cams_out_1", ""),
            ],
            "edges": [],
        }
        r = client.post("/api/workflows", json={"name": "portal-e2e", "graph": draft_unwired})
        assert r.status_code == 200, r.text
        wid = r.json()["workflow_id"]
        ts = r.json()["updated_ts"]

        # Duplicate node ID must be rejected with 422
        dup_graph = {
            "nodes": [_portal_in("same_id"), _portal_out("same_id", "same_id")],
            "edges": [],
        }
        r_dup = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "portal-e2e",
                "base_updated_ts": ts,
                "graph": dup_graph,
            },
        )
        assert r_dup.status_code in (400, 422)
        assert "duplicate" in r_dup.text

        # 2) Wire 1-in-2-out pipeline
        graph_2out = {
            "nodes": [
                {
                    "id": "src",
                    "kind": "algorithm",
                    "algorithm_name": "test/img-cam-src",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {"seed": 1},
                },
                _portal_in("cams_in"),
                _portal_out("cams_out_1", "cams_in"),
                _portal_out("cams_out_2", "cams_in"),
                {
                    "id": "ca",
                    "kind": "algorithm",
                    "algorithm_name": "test/cam-consumer-a",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {"tag": "a"},
                },
                {
                    "id": "cb",
                    "kind": "algorithm",
                    "algorithm_name": "test/cam-consumer-b",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {"tag": "b"},
                },
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "src",
                    "sourceHandle": "frames",
                    "target": "cams_in",
                    "targetHandle": "in",
                },
                {
                    "id": "e2",
                    "source": "cams_out_1",
                    "sourceHandle": "out",
                    "target": "ca",
                    "targetHandle": "frames",
                },
                {
                    "id": "e3",
                    "source": "cams_out_2",
                    "sourceHandle": "out",
                    "target": "cb",
                    "targetHandle": "frames",
                },
            ],
        }
        r = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "portal-e2e",
                "base_updated_ts": ts,
                "graph": graph_2out,
            },
        )
        assert r.status_code == 200, r.text
        ts = r.json()["updated_ts"]

        # Verify Agent GET /api/workflows/{id} portal metadata & topology_text
        wf_get = client.get(f"/api/workflows/{wid}").json()
        nodes_by_id = {n["id"]: n for n in wf_get["graph"]["nodes"]}
        assert nodes_by_id["cams_in"]["portal"]["role"] == "in"
        assert set(nodes_by_id["cams_in"]["portal"]["outputs"]) == {"cams_out_1", "cams_out_2"}
        assert nodes_by_id["cams_in"]["portal"]["resolved_source"] == {
            "node_id": "src",
            "port": "frames",
        }
        assert nodes_by_id["cams_out_1"]["portal"]["portal_id"] == "cams_in"
        assert nodes_by_id["cams_out_1"]["portal"]["valid"] is True
        assert nodes_by_id["cams_out_1"]["resolved_outputs"]["out"] == {
            "tags": ["image"],
            "arrayed": True,
            "dim_labels": ["cam"],
        }
        assert "⇢" in wf_get["graph"]["topology_text"]

        # Verify /api/resolve for hololab://graph-node/<wid>/<portal_id>
        res_in = client.get("/api/resolve", params={"ref": f"hololab://graph-node/{wid}/cams_in"})
        assert res_in.status_code == 200, res_in.text
        assert res_in.json()["resource"]["portal"]["role"] == "in"
        assert "dispatch" not in res_in.json()["related"]

        # Direct dispatch of portal node must be rejected!
        r_bad_run = client.post(f"/api/workflows/{wid}/run", json={"node_id": "cams_in"})
        assert r_bad_run.status_code == 400
        r_bad_run2 = client.post(f"/api/workflows/{wid}/run", json={"node_id": "cams_out_1"})
        assert r_bad_run2.status_code == 400

        # 3) Run whole graph!
        run_resp = client.post(f"/api/workflows/{wid}/run", json={})
        assert run_resp.status_code == 200, run_resp.text
        snap_id = run_resp.json()["snapshot_id"]
        snap = client.get(f"/api/snapshots/{snap_id}?wait_for_state=done&timeout=5").json()
        assert snap["wait_timed_out"] is False

        # Verify ZERO jobs for portals, exact 3 task jobs, identical original handle!
        job_node_ids = {j["graph_node_id"] for j in snap["jobs"]}
        assert job_node_ids == {"src", "ca", "cb"}
        jobs_by_gnode = {j["graph_node_id"]: j for j in snap["jobs"]}
        src_handle = jobs_by_gnode["src"]["output_handles"]["frames"]
        assert jobs_by_gnode["ca"]["input_handles"]["frames"] == src_handle
        assert jobs_by_gnode["cb"]["input_handles"]["frames"] == src_handle
        assert len(executed_jobs) == 3

        # 4) Rename portal-in real node ID (cams_in -> rig_cams) and save!
        renamed_graph = rename_portal_in(
            WorkflowGraph.model_validate(graph_2out), "cams_in", "rig_cams"
        ).model_dump(mode="json")
        r = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "portal-e2e",
                "base_updated_ts": ts,
                "graph": renamed_graph,
            },
        )
        assert r.status_code == 200, r.text
        ts = r.json()["updated_ts"]

        # Old snapshot MUST remain untouched (still has cams_in, same jobs/handles)
        old_snap = client.get(f"/api/snapshots/{snap_id}").json()
        old_node_ids = {n["id"] for n in old_snap["graph"]["nodes"]}
        assert "cams_in" in old_node_ids
        assert "rig_cams" not in old_node_ids

        # Analyze after rename: ca and cb MUST NOT be stale!
        an = client.post(f"/api/workflows/{wid}/analyze", json={"graph": renamed_graph}).json()
        assert an["staleness"]["src"] is None
        assert an["staleness"]["ca"] is None
        assert an["staleness"]["cb"] is None
        assert an["diff"] == []

        # 5) Delete ONLY cams_out_2 (and its edge to cb): ca MUST stay clean & unaffected!
        pruned_graph = json.loads(json.dumps(renamed_graph))
        pruned_graph["nodes"] = [
            n for n in pruned_graph["nodes"] if n["id"] not in ("cams_out_2", "cb")
        ]
        pruned_graph["edges"] = [e for e in pruned_graph["edges"] if e["source"] != "cams_out_2"]
        r = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "portal-e2e",
                "base_updated_ts": ts,
                "graph": pruned_graph,
            },
        )
        assert r.status_code == 200, r.text
        an2 = client.post(f"/api/workflows/{wid}/analyze", json={"graph": pruned_graph}).json()
        assert an2["staleness"]["src"] is None
        assert an2["staleness"]["ca"] is None

        # 6) Switch actual upstream source feeding rig_cams to a new src_alt: ca MUST become self_dirty!
        switched_graph = json.loads(json.dumps(pruned_graph))
        switched_graph["nodes"].append(
            {
                "id": "src_alt",
                "kind": "algorithm",
                "algorithm_name": "test/img-cam-src-alt",
                "algorithm_version": "0.1.0",
                "assigned_node_id": "node-1",
                "params": {"seed": 2},
            }
        )
        for edge in switched_graph["edges"]:
            if edge["target"] == "rig_cams":
                edge["source"] = "src_alt"
        an3 = client.post(f"/api/workflows/{wid}/analyze", json={"graph": switched_graph}).json()
        assert an3["staleness"]["ca"] is not None
        assert an3["staleness"]["ca"]["kind"] == "self_dirty"


# ---------------------------------------------------------------------------
# 4. IF routing + Cases full-graph & single-node compatibility through Portals
# ---------------------------------------------------------------------------


def test_portal_with_if_routing_and_cases_single_node_and_reuse(tmp_path: Path, monkeypatch):
    app = create_app(db_path=tmp_path / "gw_cases.db")
    catalog = _portal_catalog()

    with TestClient(app) as client:
        executed_jobs = _install_mock_node(app, tmp_path, catalog, monkeypatch, case_reuse=True)

        graph = {
            "variables": {
                "use_primary": VariableDeclaration(type="bool", default=True).model_dump(),
            },
            "variable_values": {"use_primary": True},
            "nodes": [
                {
                    "id": "src_a",
                    "kind": "algorithm",
                    "algorithm_name": "test/img-cam-src",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {"seed": 1},
                },
                {
                    "id": "src_b",
                    "kind": "algorithm",
                    "algorithm_name": "test/img-cam-src-alt",
                    "algorithm_version": "0.1.0",
                    # Unassigned on inactive branch — proves IF skips portal-routed inactive branch!
                    "assigned_node_id": None,
                    "params": {"seed": 2},
                },
                _portal_in("pin_a"),
                _portal_out("pout_a", "pin_a"),
                _portal_in("pin_b"),
                _portal_out("pout_b", "pin_b"),
                {
                    "id": "if_sel",
                    "kind": "intrinsic",
                    "operation": "if",
                    "algorithm_name": "@builtin/if",
                    "algorithm_version": "1",
                    "params": {"condition": "use_primary == True"},
                },
                _portal_in("pin_selected"),
                _portal_out("pout_sel_1", "pin_selected"),
                {
                    "id": "ca",
                    "kind": "algorithm",
                    "algorithm_name": "test/cam-consumer-a",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {"tag": "a"},
                },
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "src_a",
                    "sourceHandle": "frames",
                    "target": "pin_a",
                    "targetHandle": "in",
                },
                {
                    "id": "e2",
                    "source": "pout_a",
                    "sourceHandle": "out",
                    "target": "if_sel",
                    "targetHandle": "true",
                },
                {
                    "id": "e3",
                    "source": "src_b",
                    "sourceHandle": "frames",
                    "target": "pin_b",
                    "targetHandle": "in",
                },
                {
                    "id": "e4",
                    "source": "pout_b",
                    "sourceHandle": "out",
                    "target": "if_sel",
                    "targetHandle": "false",
                },
                {
                    "id": "e5",
                    "source": "if_sel",
                    "sourceHandle": "out",
                    "target": "pin_selected",
                    "targetHandle": "in",
                },
                {
                    "id": "e6",
                    "source": "pout_sel_1",
                    "sourceHandle": "out",
                    "target": "ca",
                    "targetHandle": "frames",
                },
            ],
        }
        r = client.post("/api/workflows", json={"name": "portal-if-cases", "graph": graph})
        assert r.status_code == 200, r.text
        wid = r.json()["workflow_id"]
        ts = r.json()["updated_ts"]

        # Submit full-graph Case batch for default Case
        batch_id = str(uuid4())
        r_batch = client.post(
            f"/api/workflows/{wid}/cases/batches",
            json={
                "batch_id": batch_id,
                "case_ids": ["default"],
                "version_id": None,
                "mode": "full",
            },
        )
        assert r_batch.status_code in (200, 202), r_batch.text
        batch = _poll_batch(client, wid, batch_id)
        attempt = batch["attempts"][0]
        assert attempt["state"] == "done", attempt
        snap1 = client.get(f"/api/snapshots/{attempt['snapshot_id']}").json()
        jobs1 = {j["graph_node_id"]: j for j in snap1["jobs"]}
        assert set(jobs1) == {"src_a", "ca"}
        assert jobs1["ca"]["input_handles"]["frames"] == jobs1["src_a"]["output_handles"]["frames"]

        # Single-node Case run on `ca` through portal + IF (must succeed and reuse src_a handle!)
        cases_list = client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()
        default_case = next(c for c in cases_list["cases"] if c["case_id"] == "default")
        node_batch = str(uuid4())
        r_node = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/ca/run",
            json={
                "batch_id": node_batch,
                "case_revision": default_case["revision"],
                "version_id": None,
            },
        )
        assert r_node.status_code in (200, 202), r_node.text
        node_done = _poll_batch(client, wid, node_batch)
        assert node_done["attempts"][0]["state"] == "done", node_done
        snap2 = client.get(f"/api/snapshots/{node_done['attempts'][0]['snapshot_id']}").json()
        jobs2 = {j["graph_node_id"]: j for j in snap2["jobs"]}
        assert jobs2["ca"]["input_handles"]["frames"] == jobs1["src_a"]["output_handles"]["frames"]

        # Now rename pin_selected -> selected_frames and run incremental batch:
        # BOTH src_a and ca should be reused (0 new job dispatches)!
        before_count = len(executed_jobs)
        renamed = rename_portal_in(
            WorkflowGraph.model_validate(graph), "pin_selected", "selected_frames"
        ).model_dump(mode="json")
        r_save = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "portal-if-cases",
                "base_updated_ts": ts,
                "graph": renamed,
            },
        )
        assert r_save.status_code == 200, r_save.text

        batch_reuse = str(uuid4())
        r_inc = client.post(
            f"/api/workflows/{wid}/cases/batches",
            json={
                "batch_id": batch_reuse,
                "case_ids": ["default"],
                "version_id": None,
                "mode": "incremental",
            },
        )
        assert r_inc.status_code in (200, 202), r_inc.text
        inc_done = _poll_batch(client, wid, batch_reuse)
        assert inc_done["attempts"][0]["state"] == "done", inc_done
        assert len(executed_jobs) == before_count
