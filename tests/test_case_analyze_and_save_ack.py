"""Regression tests for Case-scoped /analyze baseline and WorkflowChanged ACK save loop."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from hololab.gateway.app import create_app
from hololab.gateway.registry import NodeSession
from hololab.gateway.workflow_files import WorkflowDocument, read_document, write_document
from hololab.gateway.workflows import (
    GraphNode,
    VariableDeclaration,
    WorkflowGraph,
)
from hololab.protocol.messages import GpuInfo, PackInventoryEntry


def _catalog() -> list[dict]:
    return [
        {
            "name": "demo/extract",
            "version": "0.1.0",
            "manifest_hash": "m-extract",
            "inputs": {},
            "outputs": {},
            "params": {
                "start_seconds": {"type": "float", "default": -1.0, "optional": True},
                "end_seconds": {"type": "float", "default": -1.0, "optional": True},
                "quality": {"type": "int", "default": 92},
            },
        }
    ]


def _draft_graph(
    *,
    quality: int = 92,
    variable_values: dict | None = None,
    extra_node: bool = False,
) -> WorkflowGraph:
    nodes = [
        GraphNode(
            id="n1",
            algorithm_name="demo/extract",
            algorithm_version="0.1.0",
            assigned_node_id="node-1",
            params={"quality": quality, "start_seconds": 0.0, "end_seconds": 1.0},
            param_bindings={"start_seconds": "interval_start", "end_seconds": "interval_end"},
        )
    ]
    if extra_node:
        nodes.append(
            GraphNode(
                id="n2",
                algorithm_name="demo/extract",
                algorithm_version="0.1.0",
                assigned_node_id="node-1",
                params={"quality": 80},
            )
        )
    return WorkflowGraph(
        nodes=nodes,
        edges=[],
        variables={
            "interval_start": VariableDeclaration(type="float", description=""),
            "interval_end": VariableDeclaration(type="float", description=""),
        },
        variable_values=variable_values
        if variable_values is not None
        else {"interval_start": 4, "interval_end": 5.852},
    )


@pytest.fixture
def case_analyze_client(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOLOLAB_HOME", str(tmp_path / "user"))
    root = tmp_path / "files"
    root.mkdir()
    app = create_app(db_path=tmp_path / "db.sqlite", workflows_dir=root)
    with TestClient(app) as client:
        catalog = _catalog()
        session = NodeSession(
            node_id="node-1",
            session_id="session-1",
            node_name="local",
            ws=SimpleNamespace(send_text=AsyncMock()),
            advertised_url=None,
            gpu=GpuInfo(),
            packs=[
                PackInventoryEntry(name="demo/extract", version="0.1.0", manifest_hash="m-extract")
            ],
            protocol_v=1,
            workspace_root=str(tmp_path),
        )
        client.app.state.registry._sessions["node-1"] = session
        client.app.state.registry.catalog_json = lambda **kwargs: deepcopy(catalog)
        yield client


def _seed_case_snapshots(client: TestClient) -> tuple[str, str, str, str]:
    from hololab.gateway.preparation import resolve_recipe

    async def seed():
        app = client.app
        catalog = app.state.registry.catalog_json()

        # 1. Save current draft (default case values: start=4, end=5.852, quality=92)
        draft = _draft_graph(
            quality=92, variable_values={"interval_start": 4, "interval_end": 5.852}
        )
        row = await app.state.workflows.save_draft(workflow_id=None, name="camarray", graph=draft)
        wid = row.workflow_id

        # 2. Old legacy snapshot (case_id=None) with different quality & extra node
        legacy_graph = resolve_recipe(
            _draft_graph(
                quality=70,
                variable_values={"interval_start": 0, "interval_end": 7.0},
                extra_node=True,
            ),
            catalog,
            parameter_mode="run",
        )
        legacy_snap = await app.state.workflows.create_snapshot(workflow_id=wid, graph=legacy_graph)

        # 3. Default Case snapshot matching current draft (start=4.0, end=5.852, quality=92)
        default_prepared = resolve_recipe(
            _draft_graph(quality=92, variable_values={"interval_start": 4, "interval_end": 5.852}),
            catalog,
            parameter_mode="run",
        )
        default_snap = await app.state.workflows.create_snapshot(
            workflow_id=wid,
            graph=default_prepared,
            case_attempt=("att-default", "default"),
        )

        # 4. Named Case "case-big" snapshot with its own variable_values (start=6.0, end=7.684)
        big_prepared = resolve_recipe(
            _draft_graph(quality=92, variable_values={"interval_start": 6, "interval_end": 7.684}),
            catalog,
            parameter_mode="run",
        )
        big_snap = await app.state.workflows.create_snapshot(
            workflow_id=wid,
            graph=big_prepared,
            case_attempt=("att-big", "case-big"),
        )
        return wid, legacy_snap.snapshot_id, default_snap.snapshot_id, big_snap.snapshot_id

    return client.portal.call(seed)


def test_analyze_case_mode_uses_case_baseline_and_preserves_legacy_and_real_diffs(
    case_analyze_client: TestClient,
):
    client = case_analyze_client
    wid, _legacy_sid, _default_sid, _big_sid = _seed_case_snapshots(client)

    default_graph = _draft_graph(
        quality=92, variable_values={"interval_start": 4, "interval_end": 5.852}
    ).model_dump(mode="json")
    big_graph = _draft_graph(
        quality=92, variable_values={"interval_start": 6, "interval_end": 7.684}
    ).model_dump(mode="json")

    # Case "default" matches its own snapshot (int 4 vs float 4.0 normalized cleanly) -> 0 diffs.
    res_default = client.post(
        f"/api/workflows/{wid}/analyze",
        json={"graph": default_graph, "case_id": "default"},
    )
    assert res_default.status_code == 200, res_default.text
    assert res_default.json()["diff"] == []

    # Case "case-big" matches its own snapshot -> 0 diffs.
    res_big = client.post(
        f"/api/workflows/{wid}/analyze",
        json={"graph": big_graph, "case_id": "case-big"},
    )
    assert res_big.status_code == 200, res_big.text
    assert res_big.json()["diff"] == []

    # Legacy (no case_id) STILL compares against the case_id IS NULL snapshot -> detects real drift.
    res_legacy = client.post(
        f"/api/workflows/{wid}/analyze",
        json={"graph": default_graph},
    )
    assert res_legacy.status_code == 200, res_legacy.text
    legacy_descs = "\n".join(item["description"] for item in res_legacy.json()["diff"])
    assert "删除节点" in legacy_descs
    assert "quality" in legacy_descs

    # Real parameter change in draft MUST be detected for Case "default".
    edited_param = _draft_graph(
        quality=85, variable_values={"interval_start": 4, "interval_end": 5.852}
    ).model_dump(mode="json")
    res_param = client.post(
        f"/api/workflows/{wid}/analyze",
        json={"graph": edited_param, "case_id": "default"},
    )
    assert res_param.status_code == 200, res_param.text
    param_descs = "\n".join(item["description"] for item in res_param.json()["diff"])
    assert "quality" in param_descs
    assert "92 → 85" in param_descs

    # Real Case variable value change MUST be detected for Case "case-big", not ignored.
    edited_var = _draft_graph(
        quality=92, variable_values={"interval_start": 6, "interval_end": 8.0}
    ).model_dump(mode="json")
    res_var = client.post(
        f"/api/workflows/{wid}/analyze",
        json={"graph": edited_var, "case_id": "case-big"},
    )
    assert res_var.status_code == 200, res_var.text
    var_descs = "\n".join(item["description"] for item in res_var.json()["diff"])
    assert "end_seconds" in var_descs
    assert "7.684 → 8.0" in var_descs


def test_analyze_no_snapshot_semantics_returns_empty_diff(case_analyze_client: TestClient):
    client = case_analyze_client
    wid, *_ = _seed_case_snapshots(client)

    unrun_graph = _draft_graph(
        quality=92, variable_values={"interval_start": 1, "interval_end": 2.0}
    ).model_dump(mode="json")

    # A Case with no snapshots yet must NOT borrow legacy or other Case snapshots, and must return [].
    res_unrun = client.post(
        f"/api/workflows/{wid}/analyze",
        json={"graph": unrun_graph, "case_id": "case-never-ran"},
    )
    assert res_unrun.status_code == 200, res_unrun.text
    body = res_unrun.json()
    assert body["diff"] == []
    assert body["staleness"]["n1"]["kind"] == "self_dirty"

    # A brand-new workflow with zero snapshots at all also returns diff == [].
    new_draft = _draft_graph()
    new_row = client.portal.call(
        lambda: client.app.state.workflows.save_draft(
            workflow_id=None, name="fresh", graph=new_draft
        )
    )
    res_fresh = client.post(
        f"/api/workflows/{new_row.workflow_id}/analyze",
        json={"graph": new_draft.model_dump(mode="json")},
    )
    assert res_fresh.status_code == 200, res_fresh.text
    assert res_fresh.json()["diff"] == []


@pytest.mark.parametrize("bad_case_id", ["", "   ", 123, ["default"]])
def test_analyze_rejects_invalid_case_id(case_analyze_client: TestClient, bad_case_id):
    client = case_analyze_client
    wid, *_ = _seed_case_snapshots(client)
    res = client.post(
        f"/api/workflows/{wid}/analyze",
        json={"graph": _draft_graph().model_dump(mode="json"), "case_id": bad_case_id},
    )
    assert res.status_code == 422


def test_workflow_changed_wire_format_matches_canvas_get_and_stops_save_loop(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("HOLOLAB_HOME", str(tmp_path / "user"))
    root = tmp_path / "files"
    root.mkdir()
    path = root / "vars.workflow"
    graph = WorkflowGraph(
        nodes=[
            GraphNode(
                id="a",
                algorithm_name="p",
                algorithm_version="1.0.0",
                params={"x": 1, "explicit_null": None},
                custom_null_ext=None,
            )
        ],
        variables={
            "interval_start": VariableDeclaration(type="float", description="", default=None),
            "interval_end": VariableDeclaration(type="float", description="", default=5.5),
            "input_path": VariableDeclaration(type="path", description="", default=""),
        },
    )
    write_document(path, WorkflowDocument(id="vars", name="vars", graph=graph))

    with TestClient(create_app(db_path=tmp_path / "db.sqlite", workflows_dir=root)) as client:
        canvas_get = client.get("/api/workflows/vars?canvas=true").json()["graph"]
        # GET ?canvas=true omits schema-default None on VariableDeclaration while keeping explicit nulls.
        assert "default" not in canvas_get["variables"]["interval_start"]
        assert canvas_get["variables"]["interval_end"]["default"] == 5.5
        assert canvas_get["variables"]["input_path"]["default"] == ""
        assert canvas_get["nodes"][0]["params"]["explicit_null"] is None
        assert canvas_get["nodes"][0]["custom_null_ext"] is None

        with client.websocket_connect("/ws/frontend") as ws:
            # 1. Cosmetic position edit -> ACK and saved broadcast must match GET ?canvas=true wire shape
            #    (no `"default": null` injected on interval_start, so old clients do NOT loop).
            ws.send_json(
                {
                    "kind": "workflow_edit",
                    "payload": {
                        "id": "vars",
                        "base_rev": 0,
                        "ops": [{"op": "node.pos.set", "id": "a", "position": {"x": 42, "y": 10}}],
                        "request_id": "req-1",
                    },
                }
            )
            ack = ws.receive_json()["payload"]
            assert ack["rev"] == 1 and not ack["saved"]
            assert ack["graph"]["variables"] == canvas_get["variables"]
            assert "default" not in ack["graph"]["variables"]["interval_start"]
            assert ack["graph"]["nodes"][0]["params"]["explicit_null"] is None
            assert ack["graph"]["nodes"][0]["custom_null_ext"] is None

            saved = ws.receive_json()["payload"]
            assert saved["saved"] is True and saved["rev"] == 1
            assert saved["graph"]["variables"] == canvas_get["variables"]

            # 2. Real edit: clearing interval_end's default 5.5 -> null AND setting params.x -> null
            #    must both persist cleanly and not be masked.
            ws.send_json(
                {
                    "kind": "workflow_edit",
                    "payload": {
                        "id": "vars",
                        "base_rev": 1,
                        "ops": [
                            {
                                "op": "graph.map.set",
                                "field": "variables",
                                "key": "interval_end",
                                "value": {"type": "float", "description": "", "default": None},
                            },
                            {
                                "op": "node.map.set",
                                "id": "a",
                                "field": "params",
                                "key": "x",
                                "value": None,
                            },
                        ],
                        "request_id": "req-2",
                    },
                }
            )
            ack2 = ws.receive_json()["payload"]
            assert ack2["rev"] == 2 and not ack2["saved"]
            assert "default" not in ack2["graph"]["variables"]["interval_end"]
            assert ack2["graph"]["nodes"][0]["params"]["x"] is None

            saved2 = ws.receive_json()["payload"]
            assert saved2["saved"] is True and saved2["rev"] == 2

        disk = read_document(path)
        assert disk.graph.variables["interval_end"].default is None
        assert disk.graph.nodes[0].params["x"] is None
        assert disk.graph.nodes[0].params["explicit_null"] is None
        assert disk.graph.nodes[0].model_extra["custom_null_ext"] is None
