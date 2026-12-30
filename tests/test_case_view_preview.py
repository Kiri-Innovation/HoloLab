from __future__ import annotations

import asyncio
import json
import time
from uuid import uuid4

from fastapi.testclient import TestClient

from hololab.gateway.app import create_app
from hololab.gateway.cases import _resolve_case_preview_target
from hololab.gateway.workflows import WorkflowGraph, WorkflowStore
from hololab.persistence.db import open_database


def _pi4_like_graph(
    *,
    is_camarray: bool | None = None,
    include_view: bool = True,
    view_connected: bool = True,
    via_portal: bool = False,
    if_condition: str = "is_camarray==True",
    with_frozen_routing: bool = False,
) -> WorkflowGraph:
    nodes: list[dict] = [
        {
            "id": "pi4_extract_frames",
            "kind": "algorithm",
            "algorithm_name": "k4d/frame-extraction-4d",
            "algorithm_version": "0.1.0",
            "position": {"x": 0, "y": 0},
            "params": {},
        },
        {
            "id": "nmxwugigc8",
            "kind": "algorithm",
            "algorithm_name": "k4d/rig-frame-extraction",
            "algorithm_version": "0.1.0",
            "position": {"x": 0, "y": 120},
            "params": {},
        },
        {
            "id": "nmxwucrch1",
            "kind": "intrinsic",
            "operation": "if",
            "algorithm_name": "@builtin/if",
            "algorithm_version": "1",
            "position": {"x": 200, "y": 60},
            "params": {"condition": if_condition},
        },
        {
            "id": "downstream_algo",
            "kind": "algorithm",
            "algorithm_name": "k4d/pi4-infer",
            "algorithm_version": "0.1.0",
            "position": {"x": 450, "y": 60},
            "params": {},
        },
    ]
    edges: list[dict] = [
        {
            "id": "e_false",
            "source": "pi4_extract_frames",
            "sourceHandle": "timed_images",
            "target": "nmxwucrch1",
            "targetHandle": "false",
        },
        {
            "id": "e_true",
            "source": "nmxwugigc8",
            "sourceHandle": "frames",
            "target": "nmxwucrch1",
            "targetHandle": "true",
        },
        {
            "id": "e_down",
            "source": "nmxwucrch1",
            "sourceHandle": "out",
            "target": "downstream_algo",
            "targetHandle": "images",
        },
    ]
    view_source = "nmxwucrch1"
    if via_portal:
        nodes.extend(
            [
                {
                    "id": "p_in",
                    "kind": "intrinsic",
                    "operation": "portal-in",
                    "algorithm_name": "@builtin/portal-in",
                    "algorithm_version": "1",
                    "position": {"x": 250, "y": 140},
                    "params": {},
                },
                {
                    "id": "p_out",
                    "kind": "intrinsic",
                    "operation": "portal-out",
                    "algorithm_name": "@builtin/portal-out",
                    "algorithm_version": "1",
                    "position": {"x": 300, "y": 140},
                    "params": {"portal_id": "p_in"},
                },
            ]
        )
        edges.append(
            {
                "id": "e_to_pin",
                "source": "nmxwucrch1",
                "sourceHandle": "out",
                "target": "p_in",
                "targetHandle": "in",
            }
        )
        view_source = "p_out"
    if include_view:
        nodes.append(
            {
                "id": "viewmxwun2pi2",
                "kind": "view",
                "view_type": "artifact-preview",
                "title": "visualize",
                "position": {"x": 360, "y": 160},
            }
        )
        if view_connected:
            edges.append(
                {
                    "id": "e_view",
                    "source": view_source,
                    "sourceHandle": "out",
                    "target": "viewmxwun2pi2",
                    "targetHandle": "in",
                }
            )
    var_values = {} if is_camarray is None else {"is_camarray": is_camarray}
    execution = None
    if with_frozen_routing:
        selected = "true" if is_camarray else "false"
        unselected = "false" if is_camarray else "true"
        execution = {
            "conditional_routing": {
                "decisions": {
                    "nmxwucrch1": {
                        "node_id": "nmxwucrch1",
                        "condition": if_condition,
                        "status": "resolved",
                        "result": bool(is_camarray),
                        "selected_port": selected,
                        "unselected_port": unselected,
                        "referenced_variables": ["is_camarray"],
                        "referenced_values": {"is_camarray": bool(is_camarray)},
                        "resolved_source": None,
                        "error": None,
                    }
                },
                "active_nodes": ["nmxwucrch1", "downstream_algo"],
                "inactive_nodes": [],
                "inactive_edges": [],
            }
        }
    return WorkflowGraph(
        variables={
            "is_camarray": {"type": "bool", "default": False, "case_value_key": "k-camarray"}
        },
        variable_values=var_values,
        execution=execution,
        nodes=nodes,
        edges=edges,
    )


def test_resolve_case_preview_target_unit_branches():
    # Case 1: singleview (default False) -> pi4_extract_frames:timed_images
    g_single = _pi4_like_graph(is_camarray=None)
    assert _resolve_case_preview_target(g_single, "viewmxwun2pi2") == (
        "pi4_extract_frames",
        "timed_images",
    )

    # Case 2: camarray (True) -> nmxwugigc8:frames
    g_cam = _pi4_like_graph(is_camarray=True)
    assert _resolve_case_preview_target(g_cam, "viewmxwun2pi2") == ("nmxwugigc8", "frames")

    # Case 3: through portal-out -> portal-in -> if -> producer
    g_portal = _pi4_like_graph(is_camarray=True, via_portal=True)
    assert _resolve_case_preview_target(g_portal, "viewmxwun2pi2") == ("nmxwugigc8", "frames")

    # Case 4: frozen routing in snapshot execution
    g_frozen = _pi4_like_graph(is_camarray=True, with_frozen_routing=True)
    assert _resolve_case_preview_target(g_frozen, "viewmxwun2pi2") == ("nmxwugigc8", "frames")

    # Case 5: ordinary algorithm node keeps None required_port (all ports behavior)
    assert _resolve_case_preview_target(g_single, "downstream_algo") == ("downstream_algo", None)

    # Case 6: unconnected view -> None
    g_unconn = _pi4_like_graph(is_camarray=False, view_connected=False)
    assert _resolve_case_preview_target(g_unconn, "viewmxwun2pi2") is None

    # Case 7: malformed IF condition -> None (no exception)
    g_bad_if = _pi4_like_graph(is_camarray=False, if_condition="unknown_var == 1")
    assert _resolve_case_preview_target(g_bad_if, "viewmxwun2pi2") is None

    # Case 8: historical snapshot missing view node falls back ONLY for view wire,
    # then resolves IF strictly inside snapshot's own variable_values.
    g_old_snap_cam = _pi4_like_graph(is_camarray=True, include_view=False)
    g_draft_single = _pi4_like_graph(is_camarray=False, include_view=True)
    assert _resolve_case_preview_target(
        g_old_snap_cam, "viewmxwun2pi2", draft_graph_obj=g_draft_single
    ) == ("nmxwugigc8", "frames")


def test_case_preview_endpoint_resolves_view_per_case_port_history_and_missing(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "1")
    db_path = tmp_path / "view-preview.sqlite"

    async def seed():
        db = await open_database(db_path)
        try:
            store = WorkflowStore(db)
            draft_graph = _pi4_like_graph(is_camarray=False, include_view=True)
            wf = await store.save_draft(workflow_id=None, name="pi4-test", graph=draft_graph)
            wid = wf.workflow_id
            now = time.time()
            ver_new = "v-new"
            ver_old = "v-old"
            case_single = "default"
            case_cam = "case-camarray"
            case_fail = "case-failed"
            case_deleted = "case-deleted"

            snap_single = str(uuid4())
            snap_cam = str(uuid4())
            snap_cam_origin = str(uuid4())
            snap_fail = str(uuid4())
            snap_deleted = str(uuid4())
            snap_old_hist = str(uuid4())

            async def write_rows(conn):
                for cid, name, vals, pos in (
                    (case_cam, "camarray_1", {"k-camarray": True}, 1),
                    (case_fail, "failed_case", {"k-camarray": True}, 2),
                    (case_deleted, "deleted_case", {"k-camarray": False}, 3),
                ):
                    await conn.execute(
                        "INSERT INTO workflow_cases (case_id, workflow_id, name, values_json, revision, position) "
                        "VALUES (?, ?, ?, ?, 1, ?)",
                        (cid, wid, name, json.dumps(vals), pos),
                    )
                for vid in (ver_new, ver_old):
                    await conn.execute(
                        "INSERT INTO case_versions (version_id, workflow_id, definition_json, created_ts, favorite) "
                        "VALUES (?, ?, ?, ?, 0)",
                        (vid, wid, draft_graph.model_dump_json(), now),
                    )

                def add_snap_sql(sid, cid, graph_obj):
                    return conn.execute(
                        "INSERT INTO snapshots (snapshot_id, workflow_id, graph_json, created_ts, case_id) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (sid, wid, graph_obj.model_dump_json(), now, cid),
                    )

                await add_snap_sql(snap_single, case_single, _pi4_like_graph(is_camarray=None))
                await add_snap_sql(snap_cam_origin, case_cam, _pi4_like_graph(is_camarray=True))
                await add_snap_sql(snap_cam, case_cam, _pi4_like_graph(is_camarray=True))
                await add_snap_sql(snap_fail, case_fail, _pi4_like_graph(is_camarray=True))
                await add_snap_sql(snap_deleted, case_deleted, _pi4_like_graph(is_camarray=False))
                # Historical snapshot created BEFORE viewmxwun2pi2 existed in the graph
                await add_snap_sql(
                    snap_old_hist,
                    case_cam,
                    _pi4_like_graph(is_camarray=True, include_view=False),
                )

                for aid, cid, vid, sid, st in (
                    ("a-single", case_single, ver_new, snap_single, "done"),
                    ("a-cam", case_cam, ver_new, snap_cam, "pending"),
                    ("a-fail", case_fail, ver_new, snap_fail, "failed"),
                    ("a-del", case_deleted, ver_new, snap_deleted, "done"),
                    ("a-old", case_cam, ver_old, snap_old_hist, "done"),
                ):
                    await conn.execute(
                        "INSERT INTO case_attempts "
                        "(attempt_id, workflow_id, case_id, version_id, batch_id, case_revision, "
                        "values_json, snapshot_id, state, created_ts, mode, snapshot_published) "
                        "VALUES (?, ?, ?, ?, ?, '1', '{}', ?, ?, ?, 'incremental', 1)",
                        (aid, wid, cid, vid, str(uuid4()), sid, st, now),
                    )

                async def insert_job(
                    jid,
                    sid,
                    gnid,
                    algo,
                    state,
                    *,
                    shards=None,
                    inherit_from=None,
                    handles=(),
                ):
                    await conn.execute(
                        "INSERT INTO jobs (job_id, snapshot_id, workflow_id, graph_node_id, algorithm_name, "
                        "algorithm_version, params_json, input_handles_json, state, created_ts, updated_ts, expected_shards) "
                        "VALUES (?, ?, ?, ?, ?, '0.1.0', '{}', '{}', ?, ?, ?, ?)",
                        (jid, inherit_from or sid, wid, gnid, algo, state, now, now, shards),
                    )
                    await conn.execute(
                        "INSERT INTO snapshot_jobs (snapshot_id, graph_node_id, job_id) VALUES (?, ?, ?)",
                        (sid, gnid, jid),
                    )
                    if inherit_from is not None:
                        await conn.execute(
                            "INSERT INTO case_inherited_nodes "
                            "(snapshot_id, graph_node_id, job_id, source_snapshot_id, origin_snapshot_id, "
                            "source_version_id, origin_version_id, witness_sha256) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, 'w')",
                            (sid, gnid, jid, inherit_from, inherit_from, ver_old, ver_old),
                        )
                    for port, hid, deleted_ts in handles:
                        await conn.execute(
                            "INSERT INTO handles (handle_id, node_id, job_id, kind, "
                            "tags_json, path, created_ts, output_port_name, deleted_ts) "
                            "VALUES (?, 'node-1', ?, 'dir', '[\"colmap4d-images\"]', ?, ?, ?, ?)",
                            (hid, jid, f"p/{hid}", now, port, deleted_ts),
                        )

                # Case singleview: multi-port producer (debug + timed_images) -> view MUST pick ONLY timed_images!
                await insert_job(
                    "j-single-in",
                    snap_single,
                    "pi4_extract_frames",
                    "k4d/frame-extraction-4d",
                    "done",
                    handles=[
                        ("debug_a", "h-single-debug", None),
                        ("timed_images", "h-single-timed", None),
                    ],
                )
                await insert_job(
                    "j-single-out",
                    snap_single,
                    "downstream_algo",
                    "k4d/pi4-infer",
                    "done",
                    handles=[("debug_out", "h-out-1", None), ("video", "h-out-2", None)],
                )

                # Case camarray: inherited arrayed job on true branch -> view MUST pick frames + source_snapshot_id + arrayed=True!
                await insert_job(
                    "j-cam-in",
                    snap_cam,
                    "nmxwugigc8",
                    "k4d/rig-frame-extraction",
                    "done",
                    shards=20,
                    inherit_from=snap_cam_origin,
                    handles=[
                        ("alpha_extra", "h-cam-extra", None),
                        ("frames", "h-cam-frames", None),
                    ],
                )

                # Case fail: true branch job failed -> view MUST return None (not leak singleview or fake data)
                await insert_job(
                    "j-fail-in",
                    snap_fail,
                    "nmxwugigc8",
                    "k4d/rig-frame-extraction",
                    "failed",
                )

                # Case deleted: wired port timed_images is deleted while debug_a is still alive -> outputs MUST be {}!
                await insert_job(
                    "j-del-in",
                    snap_deleted,
                    "pi4_extract_frames",
                    "k4d/frame-extraction-4d",
                    "done",
                    handles=[
                        ("debug_a", "h-del-debug-alive", None),
                        ("timed_images", "h-del-timed-gone", now),
                    ],
                )

                # Historical snapshot (before view node existed): camarray=True -> draft view wire resolves strictly in snap_old_hist!
                await insert_job(
                    "j-old-cam",
                    snap_old_hist,
                    "nmxwugigc8",
                    "k4d/rig-frame-extraction",
                    "done",
                    handles=[("frames", "h-old-cam-frames", None)],
                )

            await db.write(write_rows)
            return {
                "wid": wid,
                "ver_new": ver_new,
                "ver_old": ver_old,
                "case_single": case_single,
                "case_cam": case_cam,
                "case_fail": case_fail,
                "case_deleted": case_deleted,
                "snap_single": snap_single,
                "snap_cam": snap_cam,
                "snap_cam_origin": snap_cam_origin,
                "snap_fail": snap_fail,
                "snap_deleted": snap_deleted,
                "snap_old_hist": snap_old_hist,
            }
        finally:
            await db.close()

    ids = asyncio.run(seed())
    app = create_app(db_path=db_path)
    with TestClient(app) as client:
        base = f"/api/workflows/{ids['wid']}/cases/previews"

        # 1. Singleview Case: view picks ONLY timed_images; algorithm output keeps all ports.
        r1 = client.get(
            f"{base}/{ids['snap_single']}",
            params={
                "case_id": ids["case_single"],
                "version_id": ids["ver_new"],
                "input_node": "viewmxwun2pi2",
                "output_node": "downstream_algo",
            },
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["input"] == {
            "job_id": "j-single-in",
            "source_snapshot_id": None,
            "arrayed": False,
            "outputs": {"timed_images": "h-single-timed"},
        }
        assert d1["output"]["outputs"] == {"debug_out": "h-out-1", "video": "h-out-2"}

        # 2. CamArray Case: view picks true branch frames with inherited source_snapshot_id & arrayed=True.
        r2 = client.get(
            f"{base}/{ids['snap_cam']}",
            params={
                "case_id": ids["case_cam"],
                "version_id": ids["ver_new"],
                "input_node": "viewmxwun2pi2",
            },
        )
        assert r2.status_code == 200
        assert r2.json()["input"] == {
            "job_id": "j-cam-in",
            "source_snapshot_id": ids["snap_cam_origin"],
            "arrayed": True,
            "outputs": {"frames": "h-cam-frames"},
        }

        # 3. Failed upstream branch -> None (honest empty, no cross-Case leakage).
        r3 = client.get(
            f"{base}/{ids['snap_fail']}",
            params={
                "case_id": ids["case_fail"],
                "version_id": ids["ver_new"],
                "input_node": "viewmxwun2pi2",
            },
        )
        assert r3.status_code == 200
        assert r3.json() == {"input": None}

        # 4. Deleted wired port -> outputs is {} (never falls back to unrelated debug_a port!).
        r4 = client.get(
            f"{base}/{ids['snap_deleted']}",
            params={
                "case_id": ids["case_deleted"],
                "version_id": ids["ver_new"],
                "input_node": "viewmxwun2pi2",
            },
        )
        assert r4.status_code == 200
        assert r4.json()["input"]["outputs"] == {}

        # 5. Historical snapshot without view node -> draft view wire resolves strictly in snapshot!
        r5 = client.get(
            f"{base}/{ids['snap_old_hist']}",
            params={
                "case_id": ids["case_cam"],
                "version_id": ids["ver_old"],
                "input_node": "viewmxwun2pi2",
            },
        )
        assert r5.status_code == 200
        assert r5.json()["input"] == {
            "job_id": "j-old-cam",
            "source_snapshot_id": None,
            "arrayed": False,
            "outputs": {"frames": "h-old-cam-frames"},
        }

        # 6. Cross-Case identity mismatch still rejected with 404.
        r6 = client.get(
            f"{base}/{ids['snap_cam']}",
            params={
                "case_id": ids["case_single"],
                "version_id": ids["ver_new"],
                "input_node": "viewmxwun2pi2",
            },
        )
        assert r6.status_code == 404
