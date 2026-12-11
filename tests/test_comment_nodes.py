"""Tests for standalone zero-port comment cards (kind='comment')."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from hololab.gateway.app import create_app
from hololab.gateway.execution import DispatchError, dispatch_graph_node
from hololab.gateway.preparation import (
    analyze_execution,
    changed_nodes,
    configuration_diff,
    context_revision,
    resolve_recipe,
)
from hololab.gateway.recipe import compose_graph, split_graph
from hololab.gateway.recipe_files import RecipeDocument, export_recipe, graph_from_document
from hololab.gateway.workflow_files import (
    WorkflowDocument,
    read_document,
    write_document,
)
from hololab.gateway.workflows import (
    GraphEdge,
    GraphNode,
    GraphPosition,
    WorkflowGraph,
    validate_snapshot,
)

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


def _make_graph(*extra_nodes: GraphNode) -> WorkflowGraph:
    return WorkflowGraph(
        nodes=[
            GraphNode(
                id="nodeA",
                algorithm_name="test/alg",
                algorithm_version="1.0.0",
                position=GraphPosition(x=10, y=20),
                params={"alpha": 1},
            ),
            *extra_nodes,
        ],
        edges=[],
    )


def test_comment_node_schema_and_legacy_compatibility():
    # Minimal comment node is valid, strips 'device', and normalizes whitespace.
    blank = GraphNode(
        id="c-blank",
        kind="comment",
        comment="   \n\t ",
        position=GraphPosition(x=50, y=60),
    )
    assert blank.comment is None
    dumped = blank.model_dump(mode="json", exclude_none=True)
    assert dumped["kind"] == "comment"
    assert "device" not in dumped

    filled = GraphNode(
        id="c1",
        kind="comment",
        comment="第一行\n第二行",
        position=GraphPosition(x=120, y=80),
    )
    assert filled.comment == "第一行\n第二行"

    # Reject pack, view, param, port_values, fan-out, and device assignment fields.
    with pytest.raises(ValidationError):
        GraphNode(id="bad1", kind="comment", algorithm_name="test/alg", algorithm_version="1.0.0")
    with pytest.raises(ValidationError):
        GraphNode(id="bad2", kind="comment", view_type="artifact-preview")
    with pytest.raises(ValidationError):
        GraphNode(id="bad3", kind="comment", params={"x": 1})
    with pytest.raises(ValidationError):
        GraphNode(id="bad4", kind="comment", port_values={"in": 1})
    with pytest.raises(ValidationError):
        GraphNode(id="bad5", kind="comment", assigned_node_id="gpu-0")
    with pytest.raises(ValidationError):
        GraphNode(id="bad6", kind="comment", arrayed_toggle=True)
    with pytest.raises(ValidationError):
        GraphNode(id="bad7", kind="comment", local_params=["alpha"])

    # Legacy node without 'kind' still normalizes to 'algorithm'.
    legacy = GraphNode.model_validate(
        {
            "id": "legacy-1",
            "algorithm_name": "test/alg",
            "algorithm_version": "1.0.0",
            "position": {"x": 0, "y": 0},
        }
    )
    assert legacy.kind == "algorithm"


def test_comment_node_rejects_any_edges_in_validate_snapshot():
    algo = GraphNode(
        id="nodeA",
        algorithm_name="test/alg",
        algorithm_version="1.0.0",
        assigned_node_id="node-1",
    )
    comment = GraphNode(id="c1", kind="comment", comment="说明卡片")

    # Standalone comment node passes validation with zero edges.
    clean_issues = validate_snapshot(
        WorkflowGraph(nodes=[algo, comment], edges=[]),
        packs_by_key={},
        online_node_ids={"node-1"},
        packs_offered_by_node={"node-1": {("test/alg", "1.0.0")}},
    )
    assert not any("c1" in issue.where or "comment" in issue.message for issue in clean_issues)

    # Incoming edge into a comment node is rejected.
    incoming_issues = validate_snapshot(
        WorkflowGraph(
            nodes=[algo, comment],
            edges=[
                GraphEdge(
                    id="e-in",
                    source="nodeA",
                    sourceHandle="out",
                    target="c1",
                    targetHandle="in",
                )
            ],
        ),
        packs_by_key={},
        online_node_ids={"node-1"},
        packs_offered_by_node={"node-1": {("test/alg", "1.0.0")}},
    )
    assert any(
        issue.where == "edge:e-in"
        and "comment nodes have no input or output ports" in issue.message
        for issue in incoming_issues
    )

    # Outgoing edge from a comment node is rejected.
    outgoing_issues = validate_snapshot(
        WorkflowGraph(
            nodes=[algo, comment],
            edges=[
                GraphEdge(
                    id="e-out",
                    source="c1",
                    sourceHandle="out",
                    target="nodeA",
                    targetHandle="in",
                )
            ],
        ),
        packs_by_key={},
        online_node_ids={"node-1"},
        packs_offered_by_node={"node-1": {("test/alg", "1.0.0")}},
    )
    assert any(
        issue.where == "edge:e-out"
        and "comment nodes have no input or output ports" in issue.message
        for issue in outgoing_issues
    )


def test_split_compose_and_recipe_export_strip_comment_cards():
    comment = GraphNode(
        id="c1",
        kind="comment",
        comment="仅画布展示",
        position=GraphPosition(x=320, y=140),
    )
    graph = _make_graph(comment)

    recipe, bindings, view_state = split_graph(graph)
    assert [n.id for n in recipe.graph.nodes] == ["nodeA"]
    assert "c1" not in bindings.devices
    assert [n.id for n in view_state.views.nodes] == ["c1"]
    assert view_state.views.nodes[0].comment == "仅画布展示"

    rebuilt = compose_graph(recipe, bindings, view_state)
    rebuilt_comment = next(n for n in rebuilt.nodes if n.id == "c1")
    assert rebuilt_comment.kind == "comment"
    assert rebuilt_comment.comment == "仅画布展示"
    assert rebuilt_comment.position == GraphPosition(x=320, y=140)

    # Portable recipe export excludes comment cards; recipe import rejects them.
    exported = export_recipe(graph, "demo", CATALOG)
    assert [n["id"] for n in exported.graph["nodes"]] == ["nodeA"]

    bad_recipe = RecipeDocument(
        name="bad",
        exported_at="2026-01-01T00:00:00Z",
        graph={"nodes": [{"id": "c1", "kind": "comment", "comment": "nope"}], "edges": []},
    )
    with pytest.raises(ValueError):
        graph_from_document(bad_recipe)


def test_comment_card_edits_are_cosmetic_cas_safe_and_roundtrip_on_disk(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("HOLOLAB_HOME", str(tmp_path / "user"))
    root = tmp_path / "files"
    root.mkdir()
    wf_path = root / "notes.workflow"
    write_document(wf_path, WorkflowDocument(id="wf-notes", name="notes", graph=_make_graph()))
    app = create_app(db_path=tmp_path / "db.sqlite", workflows_dir=root)

    with TestClient(app) as client:

        async def exercise():
            wid = "wf-notes"
            draft0 = await app.state.workflows.get_draft(wid)
            assert draft0 is not None
            ts0 = draft0.updated_ts
            rev0 = context_revision(draft0.graph, CATALOG)

            # Create baseline snapshot before adding any comment cards.
            baseline_prepared = resolve_recipe(draft0.graph, CATALOG)
            baseline_prepared.execution["draft_updated_ts"] = ts0
            snap = await app.state.workflows.create_snapshot(
                workflow_id=wid, graph=baseline_prepared
            )

            # Add, move, edit text, duplicate, and delete comment cards via WorkflowFiles.edit.
            ok, _, file_rev, err = await app.state.workflow_files.edit(
                wid,
                0,
                [
                    {
                        "op": "node.add",
                        "node": {
                            "id": "comment-1",
                            "kind": "comment",
                            "comment": "初始注释",
                            "position": {"x": 200.0, "y": 90.0},
                        },
                    }
                ],
            )
            assert ok and err is None

            ok, _, file_rev, err = await app.state.workflow_files.edit(
                wid,
                file_rev,
                [
                    {
                        "op": "node.pos.set",
                        "id": "comment-1",
                        "position": {"x": 380.0, "y": 160.0},
                    },
                    {
                        "op": "node.set",
                        "id": "comment-1",
                        "value": {"comment": "修改后的多行\n注释内容"},
                    },
                    {
                        "op": "node.add",
                        "node": {
                            "id": "comment-2",
                            "kind": "comment",
                            "comment": "复制出的卡片",
                            "position": {"x": 404.0, "y": 184.0},
                        },
                    },
                ],
            )
            assert ok and err is None

            draft1 = await app.state.workflows.get_draft(wid)
            assert draft1 is not None
            # CAS timestamp and semantic context revision MUST NOT advance.
            assert draft1.updated_ts == ts0
            assert context_revision(draft1.graph, CATALOG) == rev0
            assert changed_nodes(draft1.graph, snap.graph) == set()
            assert configuration_diff(draft1.graph, snap.graph) == []

            # Concurrent Continue commit succeeds without 409 even after comment edits.
            baseline = await app.state.workflows.get_snapshot(snap.snapshot_id)
            assert baseline is not None
            cont_prepared = resolve_recipe(draft1.graph, CATALOG)
            cont_prepared.execution["draft_updated_ts"] = ts0
            await app.state.workflows.extend_snapshot(baseline, cont_prepared, protected=set())

            # Analysis does not report staleness for comment cards.
            projected = resolve_recipe(draft1.graph, CATALOG, parameter_mode="display")
            projected.execution["display_projection"] = True
            monkeypatch.setattr(
                "hololab.gateway.preparation.prepare_execution", AsyncMock(return_value=projected)
            )
            analysis = await analyze_execution(app, wid, draft1.graph)
            assert "comment-1" not in analysis["staleness"]
            assert "comment-2" not in analysis["staleness"]
            assert analysis["diff"] == []

            # Dispatching a comment card directly is explicitly rejected.
            with pytest.raises(DispatchError, match="comment"):
                await dispatch_graph_node(
                    app,
                    workflow_id=wid,
                    graph=draft1.graph,
                    graph_node_id="comment-1",
                    base_snapshot_id=snap.snapshot_id,
                )

            # Remove one comment card, persist to disk, and verify reload fidelity.
            ok, updated_doc, _, err = await app.state.workflow_files.edit(
                wid,
                file_rev,
                [{"op": "node.remove", "id": "comment-2"}],
            )
            assert ok and err is None
            write_document(wf_path, updated_doc)
            reloaded = read_document(wf_path)
            comment_nodes = [n for n in reloaded.graph.nodes if n.kind == "comment"]
            assert len(comment_nodes) == 1
            assert comment_nodes[0].id == "comment-1"
            assert comment_nodes[0].comment == "修改后的多行\n注释内容"
            assert comment_nodes[0].position == GraphPosition(x=380.0, y=160.0)

        client.portal.call(exercise)
