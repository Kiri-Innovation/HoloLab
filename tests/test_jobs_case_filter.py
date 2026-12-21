"""Backend tests for Case-scoped job filtering and attribution on GET /api/jobs."""

from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from hololab.gateway.app import create_app
from hololab.gateway.jobs import Job, JobState
from hololab.gateway.workflows import GraphEdge, GraphNode, WorkflowGraph


def _graph() -> WorkflowGraph:
    return WorkflowGraph(
        nodes=[
            GraphNode(
                id="n1",
                algorithm_name="demo-src",
                algorithm_version="0.1.0",
                params={},
                assigned_node_id="node-a",
            ),
            GraphNode(
                id="n2",
                algorithm_name="demo-fanout",
                algorithm_version="0.1.0",
                params={},
                assigned_node_id="node-a",
            ),
        ],
        edges=[
            GraphEdge(id="e1", source="n1", sourceHandle="out", target="n2", targetHandle="in"),
        ],
    )


def test_jobs_case_filter_lineage_fanout_and_isolation(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "gw.sqlite")
    graph = _graph()
    now = time.time()

    with TestClient(app) as client:

        async def _seed() -> dict[str, str]:
            db = app.state.db
            wf = app.state.workflows
            js = app.state.jobs_store
            sjs = app.state.snapshot_jobs

            await wf.save_draft(workflow_id="wf-1", name="Main WF", graph=graph)
            await wf.save_draft(workflow_id="wf-2", name="Other WF", graph=graph)

            # Create snapshots: legacy, case-a origin + inheriting child, case-b (with legacy parent_snapshot_id), wf-2 case-a.
            snap_legacy = await wf.create_snapshot(workflow_id="wf-1", graph=graph)
            snap_a1 = await wf.create_snapshot(workflow_id="wf-1", graph=graph)
            snap_a2 = await wf.create_snapshot(workflow_id="wf-1", graph=graph)
            snap_b1 = await wf.create_snapshot(workflow_id="wf-1", graph=graph)
            snap_w2_a = await wf.create_snapshot(workflow_id="wf-2", graph=graph)

            async def _tag_snapshots(conn):
                await conn.execute(
                    "UPDATE snapshots SET case_id=? WHERE snapshot_id IN (?, ?)",
                    ("case-a", snap_a1.snapshot_id, snap_a2.snapshot_id),
                )
                await conn.execute(
                    "UPDATE snapshots SET case_id=?, parent_snapshot_id=? WHERE snapshot_id=?",
                    ("case-b", snap_legacy.snapshot_id, snap_b1.snapshot_id),
                )
                await conn.execute(
                    "UPDATE snapshots SET case_id=? WHERE snapshot_id=?",
                    ("case-a", snap_w2_a.snapshot_id),
                )
                # Case C has queued and failed attempts with snapshot_id=NULL (never materialized).
                await conn.execute(
                    "INSERT INTO case_versions (version_id, workflow_id, definition_json, created_ts) VALUES (?, ?, ?, ?)",
                    ("ver-1", "wf-1", json.dumps({"nodes": []}), now),
                )
                await conn.execute(
                    "INSERT INTO case_attempts "
                    "(attempt_id, workflow_id, case_id, version_id, batch_id, case_revision, values_json, snapshot_id, state, error, created_ts) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)",
                    ("att-q", "wf-1", "case-c", "ver-1", "b-1", "0", "{}", "queued", None, now),
                )
                await conn.execute(
                    "INSERT INTO case_attempts "
                    "(attempt_id, workflow_id, case_id, version_id, batch_id, case_revision, values_json, snapshot_id, state, error, created_ts) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)",
                    (
                        "att-f",
                        "wf-1",
                        "case-c",
                        "ver-1",
                        "b-2",
                        "0",
                        "{}",
                        "failed",
                        "prep failed",
                        now + 1,
                    ),
                )

            await db.write(_tag_snapshots)

            def _mk(
                job_id: str,
                workflow_id: str,
                snapshot_id: str | None,
                *,
                gnode: str | None = "n1",
                state: JobState = JobState.DONE,
                parent_job_id: str | None = None,
                shard_element_id: str | None = None,
                expected_shards: int | None = None,
                reused_from_job_id: str | None = None,
                ts_offset: float = 0.0,
            ) -> Job:
                return Job(
                    job_id=job_id,
                    snapshot_id=snapshot_id,
                    workflow_id=workflow_id,
                    node_id="node-a",
                    graph_node_id=gnode,
                    algorithm_name="demo-fanout" if gnode == "n2" else "demo-src",
                    algorithm_version="0.1.0",
                    params={},
                    input_handles={},
                    state=state,
                    parent_job_id=parent_job_id,
                    shard_element_id=shard_element_id,
                    expected_shards=expected_shards,
                    reused_from_job_id=reused_from_job_id,
                    created_ts=now + ts_offset,
                    updated_ts=now + ts_offset,
                )

            # Legacy regular job + ad-hoc job (snapshot_id=None)
            await js.create(_mk("j-leg", "wf-1", snap_legacy.snapshot_id, ts_offset=1))
            await sjs.attribute(snap_legacy.snapshot_id, "j-leg", "n1")
            await js.create(_mk("j-adhoc", "wf-1", None, gnode=None, ts_offset=2))

            # Case A: shared regular job + fan-out parent + 2 shards in snap_a1;
            # snap_a2 inherits j-a-shared AND p-a-fan (without copying shards into snapshot_jobs).
            await js.create(_mk("j-a-shared", "wf-1", snap_a1.snapshot_id, ts_offset=3))
            await sjs.attribute(snap_a1.snapshot_id, "j-a-shared", "n1")
            await sjs.attribute(snap_a2.snapshot_id, "j-a-shared", "n1")

            await js.create(
                _mk(
                    "p-a-fan",
                    "wf-1",
                    snap_a1.snapshot_id,
                    gnode="n2",
                    expected_shards=2,
                    ts_offset=4,
                )
            )
            await sjs.attribute(snap_a1.snapshot_id, "p-a-fan", "n2")
            await sjs.attribute(snap_a2.snapshot_id, "p-a-fan", "n2")
            await js.create(
                _mk(
                    "sh-a-1",
                    "wf-1",
                    snap_a1.snapshot_id,
                    gnode="n2",
                    parent_job_id="p-a-fan",
                    shard_element_id="e0",
                    ts_offset=5,
                )
            )
            await js.create(
                _mk(
                    "sh-a-2",
                    "wf-1",
                    snap_a1.snapshot_id,
                    gnode="n2",
                    parent_job_id="p-a-fan",
                    shard_element_id="e1",
                    ts_offset=6,
                )
            )
            # Case A also has a failed job created directly against snap_a2
            await js.create(
                _mk("j-a-fail", "wf-1", snap_a2.snapshot_id, state=JobState.FAILED, ts_offset=7)
            )

            # Case B: regular job with reused_from_job_id pointing to legacy job (must NOT pull j-leg into case-b)
            await js.create(
                _mk("j-b-1", "wf-1", snap_b1.snapshot_id, reused_from_job_id="j-leg", ts_offset=8)
            )
            await sjs.attribute(snap_b1.snapshot_id, "j-b-1", "n1")

            # Workflow 2: same case_id ("case-a") — must never leak into wf-1
            await js.create(_mk("j-w2-a", "wf-2", snap_w2_a.snapshot_id, ts_offset=9))
            await sjs.attribute(snap_w2_a.snapshot_id, "j-w2-a", "n1")

            return {
                "snap_legacy": snap_legacy.snapshot_id,
                "snap_a1": snap_a1.snapshot_id,
                "snap_a2": snap_a2.snapshot_id,
                "snap_b1": snap_b1.snapshot_id,
            }

        ids = client.portal.call(_seed)

        # 1. All jobs in wf-1 (include_cases=true)
        all_rows = client.get("/api/jobs?workflow_id=wf-1&include_cases=true").json()
        by_id = {row["job_id"]: row for row in all_rows}
        assert set(by_id) == {
            "j-leg",
            "j-adhoc",
            "j-a-shared",
            "p-a-fan",
            "sh-a-1",
            "sh-a-2",
            "j-a-fail",
            "j-b-1",
        }
        assert by_id["j-leg"]["case_id"] is None
        assert by_id["j-leg"]["snapshot_id"] == ids["snap_legacy"]
        assert by_id["j-adhoc"]["case_id"] is None
        assert by_id["j-adhoc"]["snapshot_id"] is None
        assert by_id["j-a-shared"]["case_id"] == "case-a"
        assert by_id["p-a-fan"]["case_id"] == "case-a"
        assert by_id["sh-a-1"]["case_id"] == "case-a"
        assert by_id["sh-a-2"]["case_id"] == "case-a"
        assert by_id["j-a-fail"]["case_id"] == "case-a"
        assert by_id["j-b-1"]["case_id"] == "case-b"

        # 2. Case A filter: includes shared, fan-out parent + shards, failed attempt in snap_a2; no legacy/B/wf-2
        a_rows = client.get("/api/jobs?workflow_id=wf-1&case_id=case-a").json()
        assert {r["job_id"] for r in a_rows} == {
            "j-a-shared",
            "p-a-fan",
            "sh-a-1",
            "sh-a-2",
            "j-a-fail",
        }

        # 3. Case B filter: only j-b-1 (parent_snapshot_id & reused_from_job_id never pull j-leg!)
        b_rows = client.get("/api/jobs?workflow_id=wf-1&case_id=case-b").json()
        assert [r["job_id"] for r in b_rows] == ["j-b-1"]

        # 4. Case C (queued/failed without snapshot): empty jobs AND empty runs
        assert client.get("/api/jobs?workflow_id=wf-1&case_id=case-c").json() == []
        assert client.get("/api/workflows/wf-1/runs?include_cases=true&case_id=case-c").json() == []

        # 5. include_cases=false returns only legacy + ad-hoc
        legacy_rows = client.get("/api/jobs?workflow_id=wf-1&include_cases=false").json()
        assert {r["job_id"] for r in legacy_rows} == {"j-leg", "j-adhoc"}

        # 6. Delete origin snapshot snap_a1 while snap_a2 retains j-a-shared and p-a-fan:
        #    shared job AND inherited fan-out parent + shards MUST still match case-a via snapshot_jobs lineage!
        async def _delete_origin_snap() -> None:
            async def _w(conn):
                await conn.execute("DELETE FROM snapshots WHERE snapshot_id=?", (ids["snap_a1"],))

            await app.state.db.write(_w)

        client.portal.call(_delete_origin_snap)

        a_after_delete = client.get("/api/jobs?workflow_id=wf-1&case_id=case-a").json()
        assert {r["job_id"] for r in a_after_delete} == {
            "j-a-shared",
            "p-a-fan",
            "sh-a-1",
            "sh-a-2",
            "j-a-fail",
        }
        assert all(r["case_id"] == "case-a" for r in a_after_delete)

        # Legacy-only query must STILL exclude those surviving shared Case A jobs & shards!
        legacy_after_delete = client.get("/api/jobs?workflow_id=wf-1&include_cases=false").json()
        assert {r["job_id"] for r in legacy_after_delete} == {"j-leg", "j-adhoc"}

        # Job detail endpoint also resolves authoritative case_id
        detail_shard = client.get("/api/jobs/sh-a-1").json()
        assert detail_shard["case_id"] == "case-a"
        detail_leg = client.get("/api/jobs/j-leg").json()
        assert detail_leg["case_id"] is None
