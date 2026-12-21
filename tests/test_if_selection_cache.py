"""Tests for lightweight per-Case IF selection cache and refresh-selection endpoint."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

from fastapi.testclient import TestClient

from hololab.gateway import conditional as conditional_mod
from hololab.gateway.app import create_app
from hololab.gateway.conditional import resolve_graph_routing
from hololab.gateway.if_selection_cache import (
    compute_if_input_signature,
)
from hololab.gateway.workflows import WorkflowGraph


def _build_if_graph(
    *,
    condition: str = "load_known_cams == True",
    default_load_known: bool = False,
    true_source: str = "rig_node",
    false_source: str = "sfm_node",
) -> WorkflowGraph:
    return WorkflowGraph.model_validate(
        {
            "variables": {
                "load_known_cams": {"type": "bool", "default": default_load_known},
                "unrelated_note": {"type": "string", "default": "v1"},
            },
            "variable_values": {},
            "nodes": [
                {
                    "id": "rig_node",
                    "algorithm_name": "test/rig-cams",
                    "algorithm_version": "0.1.0",
                    "position": {"x": 0, "y": 0},
                },
                {
                    "id": "rig_alt_node",
                    "algorithm_name": "test/rig-cams-alt",
                    "algorithm_version": "0.1.0",
                    "position": {"x": 0, "y": 60},
                },
                {
                    "id": "sfm_node",
                    "algorithm_name": "test/sfm-cams",
                    "algorithm_version": "0.1.0",
                    "position": {"x": 0, "y": 140},
                },
                {
                    "id": "if_node",
                    "kind": "intrinsic",
                    "operation": "if",
                    "algorithm_name": "@builtin/if",
                    "algorithm_version": "1",
                    "position": {"x": 260, "y": 80},
                    "params": {"condition": condition},
                },
                {
                    "id": "undistort_node",
                    "algorithm_name": "test/undistort",
                    "algorithm_version": "0.1.0",
                    "position": {"x": 520, "y": 80},
                },
            ],
            "edges": [
                {
                    "id": "e_true",
                    "source": true_source,
                    "sourceHandle": "cams",
                    "target": "if_node",
                    "targetHandle": "true",
                },
                {
                    "id": "e_false",
                    "source": false_source,
                    "sourceHandle": "cams",
                    "target": "if_node",
                    "targetHandle": "false",
                },
                {
                    "id": "e_out",
                    "source": "if_node",
                    "sourceHandle": "out",
                    "target": "undistort_node",
                    "targetHandle": "cams",
                },
            ],
        }
    )


def test_input_signature_strict_types_and_invalidation():
    s_true = compute_if_input_signature(
        "load_known_cams == True",
        ["load_known_cams"],
        {"load_known_cams": True, "unrelated_note": "a"},
    )
    # Unrelated variable change must NOT change signature
    s_true_unrelated = compute_if_input_signature(
        "load_known_cams == True",
        ["load_known_cams"],
        {"load_known_cams": True, "unrelated_note": "b"},
    )
    assert s_true == s_true_unrelated

    # bool True vs int 1 MUST produce distinct signatures
    s_int_one = compute_if_input_signature(
        "load_known_cams == True",
        ["load_known_cams"],
        {"load_known_cams": 1, "unrelated_note": "a"},
    )
    assert s_true != s_int_one

    # Referenced variable value change invalidates
    s_false = compute_if_input_signature(
        "load_known_cams == True",
        ["load_known_cams"],
        {"load_known_cams": False, "unrelated_note": "a"},
    )
    assert s_true != s_false

    # Condition expression edit invalidates
    s_cond = compute_if_input_signature(
        "not load_known_cams",
        ["load_known_cams"],
        {"load_known_cams": True, "unrelated_note": "a"},
    )
    assert s_true != s_cond


def test_cache_hit_skips_ast_evaluation_and_rewiring_recomputes_resolved_source():
    graph = _build_if_graph()
    # First evaluate normally to obtain a decision & signature
    routing_initial = resolve_graph_routing(graph, variable_values={"load_known_cams": True})
    dec = routing_initial.decisions["if_node"]
    assert dec.status == "resolved"
    assert dec.selected_port == "true"
    assert dec.resolved_source == {"node_id": "rig_node", "port": "cams"}

    sig = compute_if_input_signature(
        "load_known_cams == True",
        dec.referenced_variables,
        {"load_known_cams": True},
    )
    cached_row = {
        "if_node": {
            "node_id": "if_node",
            "case_id": "case-a",
            "condition_expr": dec.condition,
            "input_signature": sig,
            "status": dec.status,
            "decision": {**dec.to_dict(), "resolved_source": None},
            "updated_ts": 123.0,
        }
    }

    # On cache hit, evaluate_condition MUST NOT be called at all!
    with patch.object(
        conditional_mod,
        "evaluate_condition",
        side_effect=AssertionError("AST evaluator must not be called on cache hit"),
    ):
        hit = resolve_graph_routing(
            graph,
            variable_values={"load_known_cams": True, "unrelated_note": "changed"},
            cached_selections=cached_row,
            evaluate_on_miss=False,
        )
        assert hit.decisions["if_node"].status == "resolved"
        assert hit.decisions["if_node"].selected_port == "true"
        assert hit.decisions["if_node"].cache_state == "fresh"
        assert hit.decisions["if_node"].resolved_source == {"node_id": "rig_node", "port": "cams"}

        # Rewire `true` input to `rig_alt_node` -> resolved_source updates from LIVE edges, still zero AST eval!
        rewired_graph = _build_if_graph(true_source="rig_alt_node")
        rewired_hit = resolve_graph_routing(
            rewired_graph,
            variable_values={"load_known_cams": True},
            cached_selections=cached_row,
            evaluate_on_miss=False,
        )
        assert rewired_hit.decisions["if_node"].status == "resolved"
        assert rewired_hit.decisions["if_node"].resolved_source == {
            "node_id": "rig_alt_node",
            "port": "cams",
        }

        # Referenced var changed -> cache miss + evaluate_on_miss=False -> pending/stale, STILL zero AST eval!
        stale_res = resolve_graph_routing(
            graph,
            variable_values={"load_known_cams": False},
            cached_selections=cached_row,
            evaluate_on_miss=False,
        )
        assert stale_res.decisions["if_node"].status == "pending"
        assert stale_res.decisions["if_node"].cache_state == "stale"
        assert stale_res.decisions["if_node"].selected_port is None

    # On execution path (evaluate_on_miss=True), stale cache is NEVER used; evaluates fresh!
    fresh_exec = resolve_graph_routing(
        graph,
        variable_values={"load_known_cams": False},
        cached_selections=cached_row,
        evaluate_on_miss=True,
    )
    assert fresh_exec.decisions["if_node"].status == "resolved"
    assert fresh_exec.decisions["if_node"].selected_port == "false"
    assert fresh_exec.decisions["if_node"].resolved_source == {
        "node_id": "sfm_node",
        "port": "cams",
    }


def test_refresh_selection_endpoint_zero_jobs_persistence_and_case_isolation(tmp_path):
    db_path = tmp_path / "gw.sqlite"
    app = create_app(db_path=db_path)

    with TestClient(app) as client:
        # 1. Create workflow with IF node
        wf_graph = _build_if_graph()
        resp = client.post(
            "/api/workflows",
            json={"name": "if-cache-test", "graph": wf_graph.model_dump(mode="json")},
        )
        assert resp.status_code == 200, resp.text
        wid = resp.json()["workflow_id"]

        # 2. Fetch cases -> create Case B with load_known_cams = True
        cases_res = client.get(f"/api/workflows/{wid}/cases")
        assert cases_res.status_code == 200
        cases_data = cases_res.json()
        assert cases_data["if_selections"] == {}
        case_a = cases_data["cases"][0]["case_id"]

        create_b = client.post(f"/api/workflows/{wid}/cases", json={"name": "CaseB"})
        assert create_b.status_code in (200, 201), create_b.text
        case_b_row = create_b.json()
        case_b = case_b_row["case_id"]
        put_b = client.put(
            f"/api/workflows/{wid}/cases/{case_b}/values",
            json={"values": {"load_known_cams": True}, "revision": case_b_row["revision"]},
        )
        assert put_b.status_code == 200, put_b.text

        # 3. Click refresh-selection on Case A (False) and Case B (True) with ZERO compute nodes / unrun upstreams!
        ref_a = client.post(
            f"/api/workflows/{wid}/cases/{case_a}/nodes/if_node/refresh-selection",
            json={"condition": "load_known_cams == True"},
        )
        assert ref_a.status_code == 200, ref_a.text
        body_a = ref_a.json()
        assert body_a["status"] == "resolved"
        assert body_a["decision"]["selected_port"] == "false"
        assert body_a["decision"]["result"] is False

        ref_b = client.post(
            f"/api/workflows/{wid}/cases/{case_b}/nodes/if_node/refresh-selection",
            json={"condition": "load_known_cams == True"},
        )
        assert ref_b.status_code == 200, ref_b.text
        body_b = ref_b.json()
        assert body_b["status"] == "resolved"
        assert body_b["decision"]["selected_port"] == "true"
        assert body_b["decision"]["result"] is True

        # 4. Verify ZERO jobs, ZERO snapshots, ZERO case_attempts were created!
        async def _check_counts():
            async with app.state.db.read() as conn:
                jobs_cnt = (await (await conn.execute("SELECT COUNT(*) FROM jobs")).fetchone())[0]
                snaps_cnt = (
                    await (await conn.execute("SELECT COUNT(*) FROM snapshots")).fetchone()
                )[0]
                att_cnt = (
                    await (await conn.execute("SELECT COUNT(*) FROM case_attempts")).fetchone()
                )[0]
                sel_cnt = (
                    await (await conn.execute("SELECT COUNT(*) FROM case_if_selections")).fetchone()
                )[0]
                return jobs_cnt, snaps_cnt, att_cnt, sel_cnt

        jobs_cnt, snaps_cnt, att_cnt, sel_cnt = asyncio.run(_check_counts())
        assert (jobs_cnt, snaps_cnt, att_cnt, sel_cnt) == (0, 0, 0, 2)

        # 5. GET /cases returns isolated if_selections for BOTH cases immediately
        cases_after = client.get(f"/api/workflows/{wid}/cases").json()
        assert (
            cases_after["if_selections"][case_a]["if_node"]["decision"]["selected_port"] == "false"
        )
        assert (
            cases_after["if_selections"][case_b]["if_node"]["decision"]["selected_port"] == "true"
        )

        # 6. POST /analyze with matching cache MUST NOT re-evaluate AST!
        with patch.object(
            conditional_mod,
            "evaluate_condition",
            side_effect=AssertionError(
                "/analyze must reuse matching IF cache without re-evaluating"
            ),
        ):
            ana_a = client.post(
                f"/api/workflows/{wid}/analyze",
                json={"graph": wf_graph.model_dump(mode="json"), "case_id": case_a},
            )
            assert ana_a.status_code == 200, ana_a.text
            assert ana_a.json()["routing"]["decisions"]["if_node"]["selected_port"] == "false"
            assert ana_a.json()["routing"]["decisions"]["if_node"]["cache_state"] == "fresh"

            # Stale condition edit in /analyze returns pending/stale without AST eval or invalid_condition error!
            edited_graph = _build_if_graph(condition="not load_known_cams")
            ana_stale = client.post(
                f"/api/workflows/{wid}/analyze",
                json={"graph": edited_graph.model_dump(mode="json"), "case_id": case_a},
            )
            assert ana_stale.status_code == 200, ana_stale.text
            stale_dec = ana_stale.json()["routing"]["decisions"]["if_node"]
            assert stale_dec["status"] == "pending"
            assert stale_dec["cache_state"] == "stale"
            assert ana_stale.json()["staleness"].get("if_node", {}).get("kind") != "invalid_params"

        # 7. Unsaved newly-added IF node works if condition is supplied; non-IF node returns 422
        ref_new = client.post(
            f"/api/workflows/{wid}/cases/{case_a}/nodes/unsaved_if_node/refresh-selection",
            json={"condition": "load_known_cams == False"},
        )
        assert ref_new.status_code == 200, ref_new.text
        assert ref_new.json()["decision"]["selected_port"] == "true"

        ref_non_if = client.post(
            f"/api/workflows/{wid}/cases/{case_a}/nodes/rig_node/refresh-selection",
            json={"condition": "True"},
        )
        assert ref_non_if.status_code == 422

    # 8. Restart gateway on the SAME SQLite DB -> persisted selections survive restart!
    app2 = create_app(db_path=db_path)
    with TestClient(app2) as client2:
        cases_restarted = client2.get(f"/api/workflows/{wid}/cases").json()
        assert (
            cases_restarted["if_selections"][case_a]["if_node"]["decision"]["selected_port"]
            == "false"
        )
        assert (
            cases_restarted["if_selections"][case_b]["if_node"]["decision"]["selected_port"]
            == "true"
        )
