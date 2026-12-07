"""Regression tests for optional node-level plain-text comments.

Covers:
- Legacy graphs default to ``comment=None`` and omit empty comments on serialize.
- Persistence across DB drafts, ``.workflow`` document edits, refresh, and clear.
- Portable recipe export/import round-trip (including multi-line and slash text).
- Read-only snapshot visibility.
- Non-structural invariant: comment edits never change ``context_revision``,
  ``changed_nodes``, or ``staleness``, never unbind historical results in
  ``canvas_jobs``, and never trigger a Fork or upstream rerun on Continue.
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from hololab.gateway.app import create_app
from hololab.gateway.execution import dispatch_graph_node
from hololab.gateway.handles import Handle
from hololab.gateway.jobs import JobState, JobStateMachine, event_from_transition
from hololab.gateway.preparation import analyze_execution, changed_nodes, context_revision
from hololab.gateway.recipe import compose_graph, split_graph
from hololab.gateway.recipe_files import canonical, export_recipe, graph_from_document
from hololab.gateway.registry import NodeSession
from hololab.gateway.workflow_files import read_document
from hololab.gateway.workflows import GraphEdge, GraphNode, WorkflowGraph
from hololab.protocol.envelope import decode
from hololab.protocol.messages import GpuInfo, PackInventoryEntry


def test_legacy_graph_defaults_to_no_comment_and_normalizes_blank():
    legacy = WorkflowGraph.model_validate(
        {
            "nodes": [
                {
                    "id": "n1",
                    "algorithm_name": "demo/pack",
                    "algorithm_version": "1.0.0",
                    "params": {},
                }
            ],
            "edges": [],
        }
    )
    assert legacy.nodes[0].comment is None
    assert "comment" not in legacy.nodes[0].model_dump(exclude_none=True)

    blank = GraphNode(
        id="n2",
        algorithm_name="demo/pack",
        algorithm_version="1.0.0",
        comment="   \n\t  ",
    )
    assert blank.comment is None

    multiline = GraphNode(
        id="n3",
        algorithm_name="demo/pack",
        algorithm_version="1.0.0",
        comment="第一行\n第二行长文本说明",
    )
    assert multiline.comment == "第一行\n第二行长文本说明"


def test_split_compose_and_revision_ignore_comment():
    pack = {
        "name": "demo/pack",
        "version": "1.0.0",
        "params": {"scale": {"type": "int", "default": 2}},
        "inputs": {},
        "outputs": {"out": {"tags": ["text"], "storage": "file"}},
    }
    base = WorkflowGraph(
        nodes=[
            GraphNode(
                id="a",
                algorithm_name="demo/pack",
                algorithm_version="1.0.0",
                assigned_node_id="node-a",
                params={"scale": 2},
            )
        ],
        edges=[],
    )
    with_comment = base.model_copy(deep=True)
    with_comment.nodes[0].comment = "仅用于记录当前实验备注\n不影响计算"

    recipe, bindings, view = split_graph(with_comment)
    assert recipe.graph.nodes[0].comment is None
    assert view.nodes["a"]["comment"] == "仅用于记录当前实验备注\n不影响计算"
    assert compose_graph(recipe, bindings, view) == with_comment

    assert context_revision(base, [pack]) == context_revision(with_comment, [pack])
    assert changed_nodes(with_comment, base) == set()


def test_workflow_file_and_recipe_import_export_roundtrip_comment(tmp_path: Path):
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    app = create_app(db_path=tmp_path / "comment-io.sqlite", workflows_dir=workflows_dir)
    with TestClient(app) as client:
        graph = WorkflowGraph(
            nodes=[
                GraphNode(
                    id="n1",
                    algorithm_name="demo/alpha",
                    algorithm_version="1.0.0",
                    comment="前置预处理\n/v2 相机内参对比",
                    params={"k": 1},
                ),
                GraphNode(
                    id="n2",
                    algorithm_name="demo/beta",
                    algorithm_version="1.0.0",
                    comment=None,
                    params={},
                ),
            ],
            edges=[
                GraphEdge(
                    id="e1",
                    source="n1",
                    sourceHandle="out",
                    target="n2",
                    targetHandle="in",
                )
            ],
        )

        # Create a .workflow file via WorkflowFiles and edit comment via incremental ops.
        created = client.portal.call(
            lambda: app.state.workflow_files.create(workflows_dir, "comment-flow", graph)
        )
        wid = created["id"]
        wf_path = Path(created["path"])

        # Initial persisted comment survives read-back.
        detail = client.get(f"/api/workflows/{wid}").json()
        nodes_by_id = {n["id"]: n for n in detail["graph"]["nodes"]}
        assert nodes_by_id["n1"]["comment"] == "前置预处理\n/v2 相机内参对比"
        assert nodes_by_id["n2"].get("comment") is None

        # Incremental WS-style node.set updates comment.
        ok, doc, rev, err = client.portal.call(
            lambda: app.state.workflow_files.edit(
                wid,
                detail["rev"],
                [{"op": "node.set", "id": "n1", "value": {"comment": "更新后的多行备注\n第二行"}}],
            )
        )
        assert ok and err is None
        assert (
            next(n for n in doc.graph.nodes if n.id == "n1").comment == "更新后的多行备注\n第二行"
        )

        # Portable recipe export & import preserves comment and omits empty comments.
        exported = client.get(f"/api/workflows/{wid}/recipe")
        assert exported.status_code == 200, exported.text
        recipe_payload = exported.json()
        exported_nodes = {n["id"]: n for n in recipe_payload["graph"]["nodes"]}
        assert exported_nodes["n1"]["comment"] == "更新后的多行备注\n第二行"
        assert "comment" not in exported_nodes["n2"]

        imported_wf = client.post("/api/workflow-files/import-recipe", json=recipe_payload)
        assert imported_wf.status_code == 200, imported_wf.text
        imported_id = imported_wf.json()["id"]
        imported_detail = client.get(f"/api/workflows/{imported_id}").json()
        imported_nodes = {n["id"]: n for n in imported_detail["graph"]["nodes"]}
        assert imported_nodes["n1"]["comment"] == "更新后的多行备注\n第二行"
        assert imported_nodes["n2"].get("comment") is None

        # Direct recipe codec round-trip (including comment starting with '/').
        doc_obj = export_recipe(graph, "slash-note", [])
        assert "/v2 相机内参对比" in canonical(doc_obj)
        loaded_graph = graph_from_document(doc_obj)
        assert (
            next(n for n in loaded_graph.nodes if n.id == "n1").comment
            == "前置预处理\n/v2 相机内参对比"
        )

        # Clear comment via node.set -> null and verify disk file omits comment after flush.
        ok, doc_cleared, _, err = client.portal.call(
            lambda: app.state.workflow_files.edit(
                wid,
                rev,
                [{"op": "node.set", "id": "n1", "value": {"comment": None}}],
            )
        )
        assert ok and err is None
        assert next(n for n in doc_cleared.graph.nodes if n.id == "n1").comment is None
        client.portal.call(app.state.workflow_files.close)
        disk_doc = read_document(wf_path)
        assert next(n for n in disk_doc.graph.nodes if n.id == "n1").comment is None


def test_comment_edit_preserves_historical_result_and_continues_without_fork(tmp_path: Path):
    """Adding, editing, or clearing a node's comment must NOT invalidate its
    completed result, must NOT mark it stale, and must NOT trigger a Fork or
    re-execution of upstream when dispatching a downstream node."""

    app = create_app(db_path=tmp_path / "comment-continue.sqlite")
    with TestClient(app) as client:
        catalog = [
            {
                "name": "demo/produce",
                "version": "1.0.0",
                "params": {"gain": {"type": "int", "default": 1}},
                "inputs": {},
                "outputs": {"out": {"tags": ["text"], "storage": "file"}},
            },
            {
                "name": "demo/consume",
                "version": "1.0.0",
                "params": {"mode": {"type": "string", "default": "fast"}},
                "inputs": {"in": {"tags": ["text"], "storage": "file", "required": True}},
                "outputs": {"done": {"tags": ["text"], "storage": "file"}},
            },
        ]
        dispatched: list[str] = []

        async def send(raw: str) -> None:
            env, payload = decode(raw)
            if env.kind != "job_assign":
                return
            dispatched.append(payload.graph_node_id)
            job = await app.state.jobs_store.get(payload.job_id)
            out_port = "out" if payload.graph_node_id == "a" else "done"
            out_file = tmp_path / f"{payload.job_id}-{out_port}.txt"
            out_file.write_text("ok", encoding="utf-8")
            handle = Handle(
                handle_id=f"h-{payload.job_id}",
                job_id=payload.job_id,
                output_port_name=out_port,
                node_id="node-a",
                path=str(out_file),
                storage="file",
                tags=["text"],
            )
            await app.state.handles.register(handle)
            for state in (JobState.RUNNING, JobState.DONE):
                updated = JobStateMachine.transition(job, state)
                kind, event = event_from_transition(job, updated)
                await app.state.jobs_store.update(updated, kind, event)
                job = updated

        session = NodeSession(
            node_id="node-a",
            session_id="sess-a",
            node_name="node-a",
            ws=SimpleNamespace(send_text=send),
            advertised_url=None,
            gpu=GpuInfo(),
            packs=[
                PackInventoryEntry(name="demo/produce", version="1.0.0", manifest_hash="m1"),
                PackInventoryEntry(name="demo/consume", version="1.0.0", manifest_hash="m2"),
            ],
            protocol_v=1,
            workspace_root=str(tmp_path),
        )
        app.state.registry._sessions["node-a"] = session
        app.state.registry.catalog_json = lambda **kwargs: deepcopy(catalog)

        graph = WorkflowGraph(
            nodes=[
                GraphNode(
                    id="a",
                    algorithm_name="demo/produce",
                    algorithm_version="1.0.0",
                    assigned_node_id="node-a",
                    params={"gain": 1},
                    comment="初始备注",
                ),
                GraphNode(
                    id="b",
                    algorithm_name="demo/consume",
                    algorithm_version="1.0.0",
                    assigned_node_id="node-a",
                    params={"mode": "fast"},
                ),
            ],
            edges=[
                GraphEdge(
                    id="e1",
                    source="a",
                    sourceHandle="out",
                    target="b",
                    targetHandle="in",
                )
            ],
        )

        row = client.portal.call(
            lambda: app.state.workflows.save_draft(workflow_id=None, name="chain", graph=graph)
        )
        wid = row.workflow_id

        # 1. Dispatch upstream node 'a' -> creates snapshot S1 with 'a' done and comment preserved.
        first = client.portal.call(
            lambda: dispatch_graph_node(
                app,
                workflow_id=wid,
                graph=row.graph,
                graph_node_id="a",
                base_snapshot_id=None,
            )
        )
        snap_id = first["snapshot_id"]
        job_a_id = first["job_id"]
        assert dispatched == ["a"]

        # Read-only snapshot carries the comment present when S1 ran.
        snap_doc = client.get(f"/api/snapshots/{snap_id}").json()
        snap_a = next(n for n in snap_doc["graph"]["nodes"] if n["id"] == "a")
        assert snap_a["comment"] == "初始备注"

        # 2. Modify comment on 'a' in the draft (non-structural change).
        edited = graph.model_copy(deep=True)
        edited.nodes[0].comment = "修改后的详细说明\n不应解绑旧结果"
        saved = client.portal.call(
            lambda: app.state.workflows.save_draft(
                workflow_id=wid, name="chain", graph=edited, base_updated_ts=row.updated_ts
            )
        )

        # Historical result binding and staleness analysis remain intact.
        evidence = client.portal.call(
            lambda: analyze_execution(app, wid, saved.graph, display_only=True)
        )
        job_a = next(j for j in evidence["canvas_jobs"] if j["graph_node_id"] == "a")
        assert job_a["job_id"] == job_a_id
        assert job_a["state"] == "done"
        assert not job_a.get("historical_only")
        assert job_a["output_handles"] == {"out": f"h-{job_a_id}"}
        assert evidence["staleness"].get("a") is None
        assert evidence["diff"] == []

        # 3. Clear comment on 'a' as well and verify downstream 'b' CONTINUES on S1 (no Fork!).
        cleared = edited.model_copy(deep=True)
        cleared.nodes[0].comment = None
        saved2 = client.portal.call(
            lambda: app.state.workflows.save_draft(
                workflow_id=wid, name="chain", graph=cleared, base_updated_ts=saved.updated_ts
            )
        )
        second = client.portal.call(
            lambda: dispatch_graph_node(
                app,
                workflow_id=wid,
                graph=saved2.graph,
                graph_node_id="b",
                base_snapshot_id=snap_id,
            )
        )
        assert second["operation"] == "continue"
        assert second["snapshot_id"] == snap_id
        assert dispatched == ["a", "b"]  # 'a' was NOT re-run
