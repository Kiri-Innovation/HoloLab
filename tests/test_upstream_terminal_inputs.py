"""Even registered partial artifacts must not bypass the producer DONE gate."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hololab.gateway.execution import DispatchError, _resolve_inputs_from_snapshot
from hololab.gateway.handles import Handle, HandleBook
from hololab.gateway.jobs import Job, JobState
from hololab.gateway.registry import JobsStore, SnapshotJobsStore
from hololab.gateway.workflows import GraphEdge, GraphNode, WorkflowGraph, WorkflowStore
from hololab.persistence.db import open_database


async def seed_producer(db, graph, state, *, node_id="a"):
    workflows = WorkflowStore(db)
    draft = await workflows.save_draft(workflow_id=None, name="producer", graph=graph)
    snapshot = await workflows.create_snapshot(workflow_id=draft.workflow_id, graph=graph)
    node = next(n for n in graph.nodes if n.id == node_id)
    await JobsStore(db).create(
        Job(
            job_id="producer",
            workflow_id=draft.workflow_id,
            snapshot_id=snapshot.snapshot_id,
            algorithm_name=node.algorithm_name,
            algorithm_version=node.algorithm_version,
            graph_node_id=node.id,
            state=state,
            progress_current=1,
            progress_total=2,
            expected_shards=2,
        )
    )
    await SnapshotJobsStore(db).attribute(snapshot.snapshot_id, "producer", node.id)
    await HandleBook(db).register(
        Handle(
            handle_id="partial-artifact",
            node_id="worker",
            job_id="producer",
            output_port_name="out",
        )
    )
    return draft.workflow_id, snapshot.snapshot_id


@pytest.mark.asyncio
@pytest.mark.parametrize("state", list(JobState))
async def test_only_done_producer_can_supply_registered_handles(state, monkeypatch, tmp_path):
    inline = AsyncMock(side_effect=lambda app, sid, node, wired: wired)
    monkeypatch.setattr("hololab.gateway.constants.ensure_inline_inputs", inline)
    graph = WorkflowGraph(
        nodes=[
            GraphNode(id=n, algorithm_name="test", algorithm_version="1.0.0") for n in ("a", "b")
        ],
        edges=[GraphEdge(id="ab", source="a", sourceHandle="out", target="b", targetHandle="in")],
    )
    db = await open_database(tmp_path / "gateway.sqlite")
    try:
        wid, sid = await seed_producer(db, graph, state)
        app = SimpleNamespace(
            state=SimpleNamespace(db=db, registry=SimpleNamespace(catalog_json=lambda *, keys=None: []))
        )
        args = dict(workflow_id=wid, target_snapshot_id=sid, graph=graph, graph_node_id="b")
        if state == JobState.DONE:
            assert await _resolve_inputs_from_snapshot(app, **args) == {"in": "partial-artifact"}
        else:
            with pytest.raises(DispatchError, match=state.value):
                await _resolve_inputs_from_snapshot(app, **args)
            inline.assert_not_awaited()
    finally:
        await db.close()
