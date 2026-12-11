"""Regression tests for cosmetic-vs-semantic CAS, Continue/Fork races, and new-node staleness."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from hololab.gateway.app import create_app
from hololab.gateway.canvas_jobs import materialize_current_results
from hololab.gateway.handles import Handle
from hololab.gateway.jobs import Job, JobState
from hololab.gateway.preparation import analyze_execution, context_revision, resolve_recipe
from hololab.gateway.workflow_files import WorkflowDocument, write_document
from hololab.gateway.workflows import GraphNode, GraphPosition, WorkflowGraph

CATALOG = [
    {
        "name": "test/alg",
        "version": "1.0.0",
        "manifest_hash": "h1",
        "inputs": {},
        "outputs": {"out": {"tags": ["text"], "arrayed": False}},
        "params": {"alpha": {"type": "int", "default": 1}},
        "node_ids": ["node-1"],
    }
]


def _make_graph() -> WorkflowGraph:
    return WorkflowGraph(
        nodes=[
            GraphNode(
                id="nodeA",
                algorithm_name="test/alg",
                algorithm_version="1.0.0",
                position=GraphPosition(x=10, y=20),
                params={"alpha": 1},
            ),
            GraphNode(
                id="nodeB",
                algorithm_name="test/alg",
                algorithm_version="1.0.0",
                position=GraphPosition(x=300, y=20),
                params={"alpha": 1},
            ),
        ],
        edges=[],
    )


def _seed_editor(tmp_path, monkeypatch):
    monkeypatch.setenv("HOLOLAB_HOME", str(tmp_path / "user"))
    root = tmp_path / "files"
    root.mkdir()
    path = root / "cosmetic.workflow"
    write_document(path, WorkflowDocument(id="wf-cosmetic", name="cosmetic", graph=_make_graph()))
    return create_app(db_path=tmp_path / "db.sqlite", workflows_dir=root), path


def test_cosmetic_edits_preserve_cas_while_semantic_edits_reject_stale_commits(
    tmp_path, monkeypatch
):
    app, _ = _seed_editor(tmp_path, monkeypatch)
    with TestClient(app) as client:

        async def exercise():
            wid = "wf-cosmetic"
            draft0 = await app.state.workflows.get_draft(wid)
            assert draft0 is not None
            ts0 = draft0.updated_ts
            rev0 = context_revision(draft0.graph, CATALOG)

            # 1. Pure position drag, preview_open, comment, and view sticker edits
            #    must NOT advance workflows.updated_ts or context_revision.
            ok, _, file_rev, err = await app.state.workflow_files.edit(
                wid,
                0,
                [
                    {"op": "node.pos.set", "id": "nodeB", "position": {"x": 512.5, "y": 88.0}},
                    {"op": "node.set", "id": "nodeB", "value": {"preview_open": "out"}},
                    {"op": "node.set", "id": "nodeB", "value": {"comment": "layout note"}},
                    {
                        "op": "node.add",
                        "node": {
                            "id": "view1",
                            "kind": "view",
                            "view_type": "artifact-preview",
                            "title": "preview",
                            "position": {"x": 600.0, "y": 100.0},
                        },
                    },
                ],
            )
            assert ok and err is None
            draft1 = await app.state.workflows.get_draft(wid)
            assert draft1 is not None
            assert draft1.updated_ts == ts0
            assert context_revision(draft1.graph, CATALOG) == rev0

            # 2. Concurrent drag during create_snapshot (Fork / Initial) succeeds.
            prepared = resolve_recipe(draft1.graph, CATALOG)
            prepared.execution["draft_updated_ts"] = ts0
            ok, _, file_rev, err = await app.state.workflow_files.edit(
                wid,
                file_rev,
                [{"op": "node.pos.set", "id": "nodeB", "position": {"x": 640.0, "y": 140.0}}],
            )
            assert ok and err is None
            snap = await app.state.workflows.create_snapshot(workflow_id=wid, graph=prepared)
            assert snap.snapshot_id

            # 3. Concurrent drag during extend_snapshot (Continue) succeeds without 409.
            baseline = await app.state.workflows.get_snapshot(snap.snapshot_id)
            assert baseline is not None
            cont_prepared = resolve_recipe(draft1.graph, CATALOG)
            cont_prepared.execution["draft_updated_ts"] = ts0
            ok, _, file_rev, err = await app.state.workflow_files.edit(
                wid,
                file_rev,
                [{"op": "node.pos.set", "id": "nodeB", "position": {"x": 720.0, "y": 200.0}}],
            )
            assert ok and err is None
            await app.state.workflows.extend_snapshot(baseline, cont_prepared, protected=set())

            # 4. Real semantic parameter edit MUST advance updated_ts and reject stale commits.
            stale_ts = (await app.state.workflows.get_draft(wid)).updated_ts
            stale_baseline = await app.state.workflows.get_snapshot(snap.snapshot_id)
            stale_prepared = resolve_recipe(draft1.graph, CATALOG)
            stale_prepared.execution["draft_updated_ts"] = stale_ts
            ok, _, file_rev, err = await app.state.workflow_files.edit(
                wid,
                file_rev,
                [
                    {
                        "op": "node.map.set",
                        "id": "nodeB",
                        "field": "params",
                        "key": "alpha",
                        "value": 99,
                    }
                ],
            )
            assert ok and err is None
            after_semantic = await app.state.workflows.get_draft(wid)
            assert after_semantic.updated_ts != stale_ts

            with pytest.raises(HTTPException) as cont_err:
                await app.state.workflows.extend_snapshot(
                    stale_baseline, stale_prepared, protected=set()
                )
            assert cont_err.value.status_code == 409
            assert cont_err.value.detail == "Run head or draft changed before Continue commit"

            with pytest.raises(HTTPException) as create_err:
                await app.state.workflows.create_snapshot(workflow_id=wid, graph=stale_prepared)
            assert create_err.value.status_code == 409
            assert create_err.value.detail == "Draft changed before snapshot commit"

        client.portal.call(exercise)


def test_continue_tolerates_and_preserves_concurrent_cosmetic_patch(tmp_path, monkeypatch):
    app, _ = _seed_editor(tmp_path, monkeypatch)
    with TestClient(app) as client:

        async def setup():
            wid = "wf-cosmetic"
            draft = await app.state.workflows.get_draft(wid)
            prepared = resolve_recipe(draft.graph, CATALOG)
            prepared.execution["draft_updated_ts"] = draft.updated_ts
            snap = await app.state.workflows.create_snapshot(workflow_id=wid, graph=prepared)
            baseline = await app.state.workflows.get_snapshot(snap.snapshot_id)
            cont_prepared = resolve_recipe(draft.graph, CATALOG)
            cont_prepared.execution["draft_updated_ts"] = draft.updated_ts
            return wid, snap.snapshot_id, baseline, cont_prepared

        wid, sid, baseline, cont_prepared = client.portal.call(setup)

        # Simulate concurrent PATCH .../cosmetic mirroring position/comment to latest snapshot.
        resp = client.patch(
            f"/api/workflows/{wid}/graph-nodes/nodeB/cosmetic",
            json={"position": {"x": 888.0, "y": 333.0}, "comment": "kept"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["mirrored_to"] == sid

        async def commit_and_verify():
            await app.state.workflows.extend_snapshot(baseline, cont_prepared, protected=set())
            after = await app.state.workflows.get_snapshot(sid)
            node_b = next(n for n in after.graph.nodes if n.id == "nodeB")
            assert node_b.position.x == 888.0 and node_b.position.y == 333.0
            assert node_b.comment == "kept"

        client.portal.call(commit_and_verify)


def test_brand_new_unrun_node_reports_never_run_instead_of_config_changed(tmp_path, monkeypatch):
    app, _ = _seed_editor(tmp_path, monkeypatch)
    with TestClient(app) as client:

        async def exercise():
            wid = "wf-cosmetic"
            draft = await app.state.workflows.get_draft(wid)
            base_prepared = resolve_recipe(draft.graph, CATALOG)
            base_prepared.execution["draft_updated_ts"] = draft.updated_ts
            snap = await app.state.workflows.create_snapshot(workflow_id=wid, graph=base_prepared)

            # Seed a completed job for nodeA only; edit nodeB; add brand-new nodeC.
            await app.state.jobs_store.create(
                Job(
                    job_id="job-a",
                    snapshot_id=snap.snapshot_id,
                    workflow_id=wid,
                    node_id="node-1",
                    graph_node_id="nodeA",
                    algorithm_name="test/alg",
                    algorithm_version="1.0.0",
                    params={"alpha": 1},
                    input_handles={},
                    state=JobState.DONE,
                )
            )
            await app.state.snapshot_jobs.attribute(snap.snapshot_id, "job-a", "nodeA")

            edited_graph = draft.graph.model_copy(deep=True)
            next(n for n in edited_graph.nodes if n.id == "nodeB").params["alpha"] = 2
            edited_graph.nodes.append(
                GraphNode(
                    id="nodeC",
                    algorithm_name="test/alg",
                    algorithm_version="1.0.0",
                    position=GraphPosition(x=600, y=20),
                    params={"alpha": 1},
                )
            )
            projected = resolve_recipe(edited_graph, CATALOG, parameter_mode="display")
            projected.execution["display_projection"] = True
            monkeypatch.setattr(
                "hololab.gateway.preparation.prepare_execution", AsyncMock(return_value=projected)
            )

            analysis = await analyze_execution(app, wid, edited_graph)
            assert analysis["staleness"]["nodeA"] is None
            assert analysis["staleness"]["nodeB"]["title"] == "有效配置与上次运行不同"
            assert analysis["staleness"]["nodeC"]["kind"] == "self_dirty"
            assert analysis["staleness"]["nodeC"]["title"] == "尚无成功运行结果"
            assert analysis["staleness"]["nodeC"]["changeReasons"] == []

        client.portal.call(exercise)


def test_batched_materialize_resolves_reused_lineage_and_outputs(tmp_path, monkeypatch):
    app, _ = _seed_editor(tmp_path, monkeypatch)
    with TestClient(app) as client:

        async def exercise():
            wid = "wf-cosmetic"
            draft = await app.state.workflows.get_draft(wid)
            prepared = resolve_recipe(draft.graph, CATALOG)
            prepared.execution["draft_updated_ts"] = draft.updated_ts
            snap1 = await app.state.workflows.create_snapshot(workflow_id=wid, graph=prepared)
            snap2 = await app.state.workflows.create_snapshot(
                workflow_id=wid, graph=prepared, parent_snapshot_id=snap1.snapshot_id
            )
            await app.state.jobs_store.create(
                Job(
                    job_id="job-origin",
                    snapshot_id=snap1.snapshot_id,
                    workflow_id=wid,
                    node_id="node-1",
                    graph_node_id="nodeA",
                    algorithm_name="test/alg",
                    algorithm_version="1.0.0",
                    params={"alpha": 1},
                    input_handles={},
                    state=JobState.DONE,
                )
            )
            await app.state.jobs_store.create(
                Job(
                    job_id="job-reused",
                    snapshot_id=snap1.snapshot_id,
                    workflow_id=wid,
                    node_id="node-1",
                    graph_node_id="nodeA",
                    algorithm_name="test/alg",
                    algorithm_version="1.0.0",
                    params={"alpha": 1},
                    input_handles={},
                    state=JobState.DONE,
                    reused_from_job_id="job-origin",
                )
            )
            handle = Handle(
                handle_id="handle-out-1",
                job_id="job-origin",
                node_id="node-1",
                output_port_name="out",
                path="/tmp/out.txt",
                storage="file",
                tags=["text"],
            )
            await app.state.handles.register(handle)
            selected = [{"job_id": "job-reused", "graph_node_id": "nodeA", "state": "done"}]
            outputs = await materialize_current_results(
                app,
                wid,
                prepared,
                snap2.snapshot_id,
                cleared={"nodeB"},
                selected=selected,
                include_outputs=True,
            )
            assert (
                await app.state.snapshot_jobs.get_job_at(snap2.snapshot_id, "nodeA") == "job-origin"
            )
            assert outputs == {"nodeA": {"out": handle.handle_id}}

            # include_outputs=False skips handle reads while still writing attribution.
            snap3 = await app.state.workflows.create_snapshot(
                workflow_id=wid, graph=prepared, parent_snapshot_id=snap2.snapshot_id
            )
            empty = await materialize_current_results(
                app,
                wid,
                prepared,
                snap3.snapshot_id,
                cleared={"nodeB"},
                selected=selected,
                include_outputs=False,
            )
            assert empty == {}
            assert (
                await app.state.snapshot_jobs.get_job_at(snap3.snapshot_id, "nodeA") == "job-origin"
            )

        client.portal.call(exercise)
