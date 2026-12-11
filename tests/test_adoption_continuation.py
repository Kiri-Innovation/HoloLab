"""Exercise adopted results through the actual canvas, prepare and Continue routes."""

import copy
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from hololab.gateway.app import create_app
from hololab.gateway.execution import DispatchError, _resolve_inputs_from_snapshot
from hololab.gateway.handles import Handle
from hololab.gateway.jobs import Job, JobState
from hololab.gateway.registry import NodeSession
from hololab.gateway.workflows import GraphEdge, GraphNode, WorkflowGraph
from hololab.protocol.messages import GpuInfo, PackInventoryEntry

WORKFLOW = "adoption-continuation"
WORKER = "test-worker"
ADOPTED = [f"{branch}{stage}" for branch in ("left", "right") for stage in (1, 2, 3)]
ORDINARY = ["left0", "right0"] + [f"other{i}" for i in range(37)]
PRODUCER_SHA = "1" * 64
TARGET_SHA = "2" * 64


def catalog():
    result = []
    for name, version, sha in (
        ("ordinary", "1.0.0", None),
        ("adoptable", "1.0.0", PRODUCER_SHA),
        ("adoptable", "2.0.0", TARGET_SHA),
    ):
        result.append(
            {
                "name": name,
                "version": version,
                "manifest_hash": "test",
                "inputs": {"in": {"storage": "file", "tags": ["demo"], "optional": True}},
                "outputs": {"out": {"storage": "file", "tags": ["demo"]}},
                "params": {"value": {"type": "int", "default": 0}},
                "code_sha256": sha,
                "locations_by_node": {WORKER: [{"effective": True, "code_sha256": sha}]},
            }
        )
    return result


def make_graph():
    nodes = [
        GraphNode(
            id=nid,
            algorithm_name="adoptable" if nid in ADOPTED else "ordinary",
            algorithm_version="2.0.0" if nid in ADOPTED else "1.0.0",
            assigned_node_id=WORKER,
            params={"value": 0},
        )
        for nid in ORDINARY + ADOPTED + ["next", "consumer"]
    ]
    edges = [
        GraphEdge(
            id=f"edge-{branch}{stage}",
            source=f"{branch}{stage - 1}",
            sourceHandle="out",
            target=f"{branch}{stage}",
            targetHandle="in",
        )
        for branch in ("left", "right")
        for stage in (1, 2, 3)
    ]
    edges.append(
        GraphEdge(
            id="consume", source="left3", sourceHandle="out", target="consumer", targetHandle="in"
        )
    )
    edges.append(
        GraphEdge(
            id="next-input", source="other0", sourceHandle="out", target="next", targetHandle="in"
        )
    )
    return WorkflowGraph(nodes=nodes, edges=edges)


async def seed_job(app, snapshot, nid, *, version="1.0.0", suffix="", state=JobState.DONE):
    jid = f"job-{nid}{suffix}"
    incoming = next((edge for edge in snapshot.graph.edges if edge.target == nid), None)
    await app.state.jobs_store.create(
        Job(
            job_id=jid,
            node_id=WORKER,
            graph_node_id=nid,
            workflow_id=WORKFLOW,
            snapshot_id=snapshot.snapshot_id,
            state=state,
            params={"value": 0},
            algorithm_name="adoptable" if nid in ADOPTED else "ordinary",
            algorithm_version=version,
            input_handles={"in": f"handle-{incoming.source}"} if incoming else {},
        )
    )
    if state == JobState.DONE:
        await app.state.handles.register(
            Handle(
                handle_id=f"handle-{nid}{suffix}",
                node_id=WORKER,
                job_id=jid,
                output_port_name="out",
                path=f"/test/{jid}",
                storage="file",
                tags=["demo"],
            )
        )
        if nid in ADOPTED:
            await app.state.jobs_store.set_code_identity(jid, {"sha256": PRODUCER_SHA})
    return jid


@pytest.fixture
def instance(tmp_path):
    app = create_app(db_path=tmp_path / "adoption.sqlite")
    with TestClient(app) as client:
        packs = catalog()
        ws = MagicMock()
        ws.send_text = AsyncMock()
        app.state.registry._sessions[WORKER] = NodeSession(
            node_id=WORKER,
            session_id="test",
            node_name="test",
            ws=ws,
            advertised_url=None,
            gpu=GpuInfo(),
            protocol_v=1,
            packs=[
                PackInventoryEntry(name=p["name"], version=p["version"], manifest_hash="test")
                for p in packs
            ],
        )
        from hololab.package_identity import package_key

        def catalog_for_keys(*, keys=None, sessions=None):
            return [
                pack for pack in packs
                if keys is None or package_key(pack["name"], pack["version"]) in keys
            ]

        app.state.registry.catalog_json = catalog_for_keys
        yield client, app, ws, packs


async def seed(app, packs, mode):
    from hololab.gateway.preparation import resolve_recipe

    draft = make_graph()
    await app.state.workflows.save_draft(workflow_id=WORKFLOW, name="Adoption test", graph=draft)
    old = draft.model_copy(deep=True)
    for node in old.nodes:
        if node.id in ADOPTED:
            node.algorithm_version = "1.0.0"
    old = resolve_recipe(old, packs)
    origin = await app.state.workflows.create_snapshot(workflow_id=WORKFLOW, graph=old)
    for nid in ORDINARY + ADOPTED:
        await seed_job(app, origin, nid)
    source = origin
    if mode == "missing-origin":
        source = await app.state.workflows.create_snapshot(
            workflow_id=WORKFLOW,
            graph=old,
            parent_snapshot_id=origin.snapshot_id,
        )
        await app.state.snapshot_jobs.attribute_many(
            source.snapshot_id, [(f"job-{nid}", nid) for nid in ORDINARY + ADOPTED]
        )
    graph = resolve_recipe(draft, packs)
    records = {
        nid: {
            "job": f"job-{nid}",
            "source_snapshot": origin.snapshot_id,
            "membership": source.snapshot_id,
            "producer_version": "1.0.0",
            "producer_sha": PRODUCER_SHA,
            "target_version": "2.0.0",
            "target_sha": TARGET_SHA,
            "outputs": {"out": f"handle-{nid}"},
            "inputs": {"in": f"handle-{edge.source}"},
        }
        for edge in graph.edges
        if (nid := edge.target) in ADOPTED
    }
    authorization = graph.model_copy(deep=True)
    authorization.execution["draft_updated_ts"] = (
        await app.state.workflows.get_draft(WORKFLOW)
    ).updated_ts
    authorization.execution["result_adoption"] = {"kind": "zero_execution", "sources": records}
    members = {nid: f"job-{nid}" for nid in ORDINARY + ADOPTED}
    authorized = await app.state.workflows.create_snapshot(
        workflow_id=WORKFLOW,
        graph=authorization,
        parent_snapshot_id=source.snapshot_id,
        adopted_members=members,
        expected_attempts={nid: members[nid] for nid in ADOPTED},
    )
    carried = copy.deepcopy(records)
    if mode == "forged":
        carried["left1"]["producer_sha"] = "3" * 64
    if mode == "wrong-input":
        carried["left1"]["inputs"]["in"] = "handle-right0"
    if mode == "wrong-membership":
        carried["left1"]["membership"] = "forged-snapshot"
    if mode == "malformed":
        carried["left1"] = ["invalid"]
    if mode == "wrong-output":
        carried["left1"]["outputs"]["out"] = "handle-right1"
    if mode == "canonical":
        graph.execution["inherited_adoptions"] = carried
    else:
        graph.execution["continuation_evidence"] = [{"inherited_adoptions": carried}, {}]
    if mode == "cleared":
        graph.execution["inherited_adoptions"] = {
            nid: record for nid, record in carried.items() if nid.startswith("right")
        }
    if mode == "later-history-entry":
        graph.execution["continuation_evidence"].reverse()
    head = await app.state.workflows.create_snapshot(
        workflow_id=WORKFLOW,
        graph=graph,
        parent_snapshot_id=authorized.snapshot_id,
    )
    await app.state.snapshot_jobs.attribute_many(
        head.snapshot_id, [(jid, nid) for nid, jid in members.items()]
    )
    return head, authorized, origin


def canvas(client):
    reply = client.get(f"/api/workflows/{WORKFLOW}/canvas-state")
    assert reply.status_code == 200, reply.text
    payload = reply.json()
    return {j["graph_node_id"]: j for j in payload["canvas_jobs"]}, payload["staleness"]


async def resolve_consumer(app, head):
    from hololab.gateway.preparation import prepare_execution

    draft = await app.state.workflows.get_draft(WORKFLOW)
    prepared = await prepare_execution(
        app, draft.graph, required={"consumer"}, workflow_id=WORKFLOW
    )
    return await _resolve_inputs_from_snapshot(
        app,
        workflow_id=WORKFLOW,
        target_snapshot_id=head.snapshot_id,
        graph=prepared,
        graph_node_id="consumer",
    )


@pytest.mark.parametrize("mode", ["canonical", "legacy", "missing-origin"])
@pytest.mark.parametrize("target", ["next", "consumer"])
def test_adoptions_before_and_after_real_continue(instance, mode, target):
    client, app, ws, packs = instance
    head, authorized, origin = client.portal.call(seed, app, packs, mode)
    if mode == "missing-origin":
        removed = client.delete(f"/api/snapshots/{origin.snapshot_id}")
        assert removed.status_code == 200, removed.text
    before, stale = canvas(client)
    assert len(before) == 45
    assert all(
        before[nid]["job_id"] == f"job-{nid}" and stale[nid] is None for nid in ORDINARY + ADOPTED
    )
    prepare = client.post(f"/api/workflows/{WORKFLOW}/prepare", json={"node_id": "consumer"})
    assert prepare.status_code == 200, prepare.text
    assert prepare.json()["run_blockers"] == []
    assert client.portal.call(resolve_consumer, app, head) == {"in": "handle-left3"}
    ws.send_text.assert_not_awaited()

    result = client.post(
        f"/api/workflows/{WORKFLOW}/dispatch/{target}", params={"base_snapshot_id": head.snapshot_id}
    )
    assert result.status_code == 200, result.text
    assert result.json()["operation"] == "continue"
    assert result.json()["snapshot_id"] == head.snapshot_id

    def read(sid):
        return client.portal.call(app.state.workflows.get_snapshot, sid).graph

    records = read(authorized.snapshot_id).execution["result_adoption"]["sources"]
    assert read(head.snapshot_id).execution["inherited_adoptions"] == records
    after, stale = canvas(client)
    assert all(after[nid] == before[nid] and stale[nid] is None for nid in before)
    assert client.portal.call(resolve_consumer, app, head) == {"in": "handle-left3"}
    assert len(client.get(f"/api/workflows/{WORKFLOW}/runs").json()) == 3
    assigned = client.portal.call(app.state.jobs_store.get, result.json()["job_id"])
    assert assigned.input_handles == {"in": "handle-left3" if target == "consumer" else "handle-other0"}


@pytest.mark.parametrize(
    "mode",
    [
        "forged",
        "wrong-input",
        "wrong-membership",
        "wrong-output",
        "malformed",
        "cleared",
        "later-history-entry",
        "replaced-input",
        "rewired",
        "changed-params",
        "target-identity",
        "revoked",
        "deleted-output",
        "deleted-input",
        "rerun",
    ],
)
def test_invalid_adoption_cannot_supply_canvas_or_consumer(instance, mode):
    client, app, _, packs = instance
    head, authorized, _ = client.portal.call(seed, app, packs, mode)
    draft = make_graph()
    if mode == "changed-params":
        next(n for n in draft.nodes if n.id == "left1").params["value"] = 9
    if mode == "rewired":
        next(edge for edge in draft.edges if edge.target == "left1").source = "right0"
    if mode in {"changed-params", "rewired"}:

        async def save():
            await app.state.workflows.save_draft(workflow_id=WORKFLOW, name="Changed", graph=draft)

        client.portal.call(save)
    if mode == "replaced-input":
        client.portal.call(lambda: seed_job(app, head, "left0", suffix="-new"))
    if mode == "rerun":
        client.portal.call(
            lambda: seed_job(
                app, head, "left1", version="2.0.0", suffix="-new", state=JobState.CANCELLED
            )
        )
    if mode == "target-identity":
        packs[-1]["locations_by_node"][WORKER][0]["code_sha256"] = "5" * 64
    if mode == "revoked":
        reply = client.delete(f"/api/snapshots/{authorized.snapshot_id}")
        assert reply.status_code == 200, reply.text
    if mode in {"deleted-output", "deleted-input"}:
        handle = "handle-left1" if mode == "deleted-output" else "handle-left0"
        assert client.portal.call(app.state.handles.mark_deleted, handle)

    jobs, stale = canvas(client)
    assert "left1" not in jobs and "left3" not in jobs
    assert stale["left1"]["kind"] == "self_dirty"
    assert all(nid in jobs for nid in ORDINARY)
    if mode not in {"later-history-entry", "target-identity", "revoked"}:
        assert all(nid in jobs for nid in ("right1", "right2", "right3"))
    with pytest.raises(DispatchError, match=r"no longer effective|installation changed"):
        client.portal.call(resolve_consumer, app, head)


def test_continue_does_not_reauthorize_rejected_records(instance):
    client, app, _, packs = instance
    head, _, _ = client.portal.call(seed, app, packs, "forged")
    response = client.post(
        f"/api/workflows/{WORKFLOW}/dispatch/next",
        params={"base_snapshot_id": head.snapshot_id},
    )
    assert response.status_code == 200, response.text
    assert response.json()["operation"] == "continue"
    snapshot = client.portal.call(app.state.workflows.get_snapshot, head.snapshot_id)
    assert set(snapshot.graph.execution["inherited_adoptions"]) == {"right1", "right2", "right3"}
    jobs, _ = canvas(client)
    assert set(jobs) - set(ORDINARY) == {"right1", "right2", "right3", "next"}


def test_rerun_fork_does_not_clone_authority(instance, monkeypatch):
    client, app, _, packs = instance
    _, authorized, _ = client.portal.call(seed, app, packs, "canonical")
    monkeypatch.setattr("hololab.gateway.app.run_snapshot", AsyncMock())
    response = client.post(f"/api/snapshots/{authorized.snapshot_id}/rerun-from/left1")
    assert response.status_code == 200, response.text
    sid = response.json()["new_snapshot_id"]
    new = client.portal.call(app.state.workflows.get_snapshot, sid)
    original = client.portal.call(app.state.workflows.get_snapshot, authorized.snapshot_id)
    assert "result_adoption" not in new.graph.execution
    assert set(new.graph.execution["inherited_adoptions"]) == {"right1", "right2", "right3"}
    assert set(original.graph.execution["result_adoption"]["sources"]) == set(ADOPTED)
    detail = client.get(f"/api/snapshots/{sid}").json()
    assert {job["graph_node_id"] for job in detail["jobs"]} == set(ORDINARY) | {
        "right1",
        "right2",
        "right3",
    }
