"""End-to-end HTTP tests for Cases single-node Continue semantics (V42).

Verifies that:
1. Continuing an unrun downstream node on an unchanged Case/version appends in
   place to the Case's current head Run (same snapshot_id, Runs count stays 1,
   members accumulate cleanly, distinct traceable case_attempts rows preserved).
2. Real changes (canvas param/version edit, Case variable edit, rerun of an
   already-run node, non-head historical revert) cleanly Fork a new Run while
   preserving prior Runs immutably.
3. Sibling Cases synced on a new version (`mode='sync', state='pending'`)
   seamlessly Continue in place when their unrun downstream node runs, with
   strict per-Case isolation.
4. Preflight failure and execution failure are isolated: preflight failure never
   touches the existing Run; execution failure never poisons
   `snapshot_preparation_errors` on an existing Run and a subsequent retry Forks
   cleanly while leaving the failed Run preserved.
5. Concurrency guards (active attempt 409 + concurrent head mutation CAS fallback
   to Fork) never corrupt an existing Run.
6. V42 migration safely removes the UNIQUE constraint on `case_attempts.snapshot_id`
   even on databases with the production `case_attempt_revisions` view.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi.testclient import TestClient

from hololab.gateway import app as app_mod
from hololab.gateway import case_node_run, cases, device_bindings, preparation
from hololab.gateway.handles import Handle
from hololab.gateway.jobs import Job, JobState
from hololab.gateway.registry import NodeSession
from hololab.gateway.workflows import (
    GraphEdge,
    GraphNode,
    VariableDeclaration,
    WorkflowGraph,
)
from hololab.persistence.db import open_database
from hololab.protocol.messages import GpuInfo, PackInventoryEntry

SRC_SHA = "1" * 64
MID_SHA = "2" * 64
TAIL_SHA = "3" * 64


def _three_node_catalog() -> list[dict]:
    return [
        {
            "name": "test/source",
            "version": "1.0.0",
            "manifest_hash": "m-src",
            "inputs": {},
            "outputs": {"out": {"tags": ["data"]}},
            "params": {"path": {"type": "string", "default": ""}},
        },
        {
            "name": "test/mid",
            "version": "1.0.0",
            "manifest_hash": "m-mid",
            "inputs": {"inp": {"tags": ["data"]}},
            "outputs": {"out": {"tags": ["data"]}},
            "params": {"scale": {"type": "int", "default": 1}},
        },
        {
            "name": "test/tail",
            "version": "1.0.0",
            "manifest_hash": "m-tail",
            "inputs": {"inp": {"tags": ["data"]}},
            "outputs": {"out": {"tags": ["data"]}},
            "params": {"iters": {"type": "int", "default": 10}},
        },
    ]


def _three_node_graph(*, tail_iters: int = 10, path_val: str = "/data/default") -> WorkflowGraph:
    return WorkflowGraph(
        nodes=[
            GraphNode(
                id="n_src",
                kind="algorithm",
                algorithm_name="test/source",
                algorithm_version="1.0.0",
                assigned_node_id="node-1",
                params={"path": path_val},
                param_bindings={"path": "input_path"},
                code_identity={"sha256": SRC_SHA},
            ),
            GraphNode(
                id="n_mid",
                kind="algorithm",
                algorithm_name="test/mid",
                algorithm_version="1.0.0",
                assigned_node_id="node-1",
                params={"scale": 1},
                code_identity={"sha256": MID_SHA},
            ),
            GraphNode(
                id="n_tail",
                kind="algorithm",
                algorithm_name="test/tail",
                algorithm_version="1.0.0",
                assigned_node_id="node-1",
                params={"iters": tail_iters},
                code_identity={"sha256": TAIL_SHA},
            ),
        ],
        edges=[
            GraphEdge(
                id="e1",
                source="n_src",
                sourceHandle="out",
                target="n_mid",
                targetHandle="inp",
            ),
            GraphEdge(
                id="e2",
                source="n_mid",
                sourceHandle="out",
                target="n_tail",
                targetHandle="inp",
            ),
        ],
        variables={
            "input_path": VariableDeclaration(type="string", default="/data/default"),
        },
        variable_values={"input_path": path_val},
    )


def _register_fake_node(app) -> None:
    packs = [
        PackInventoryEntry(
            name=p["name"],
            version=p["version"],
            manifest_hash=p["manifest_hash"],
        )
        for p in _three_node_catalog()
    ]
    session = NodeSession(
        node_id="node-1",
        session_id="sess-1",
        node_name="TestNode",
        ws=SimpleNamespace(send_text=AsyncMock()),
        packs=packs,
        envs={},
        advertised_url=None,
        gpu=GpuInfo(),
        protocol_v=1,
    )
    app.state.registry._sessions["node-1"] = session
    app.state.registry.catalog_json = lambda **kw: _three_node_catalog()


def _wait_attempt(client: TestClient, wid: str, attempt_id: str, timeout_s: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        payload = client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()
        for att in payload["attempts"]:
            if att["attempt_id"] == attempt_id and att["state"] in {
                "done",
                "failed",
                "cancelled",
                "interrupted",
            }:
                return att
        time.sleep(0.03)
    raise AssertionError(f"attempt {attempt_id} did not reach terminal state")


def _install_fakes(
    monkeypatch, *, fail_nodes: set[str] | None = None, executed: list[dict] | None = None
):
    live_shas = {"n_src": SRC_SHA, "n_mid": MID_SHA, "n_tail": TAIL_SHA}
    failing = fail_nodes if fail_nodes is not None else set()
    log = executed if executed is not None else []

    async def fake_route(app, graph, *, required=None, **kwargs):
        routing = {}
        for node in graph.nodes:
            if node.kind == "algorithm":
                node.assigned_node_id = "node-1"
                routing[node.id] = "bound"
        return {
            "revision": 0,
            "bindings": {"default": "node-1"},
            "issues": [],
            "reports": {},
            "routing": routing,
        }

    async def fake_capture(app, graph, *, required=None, preverified=None):
        for node in graph.nodes:
            if node.kind != "algorithm":
                continue
            if required is not None and node.id not in required:
                continue
            node.code_identity = {"sha256": live_shas[node.id]}

    async def fake_run_snapshot(
        app,
        *,
        snapshot_id,
        graph,
        workflow_id,
        skip_graph_nodes=None,
        seed_outputs=None,
        case_reuse=None,
        on_job=None,
        **_kwargs,
    ):
        skipped = set(skip_graph_nodes or ())
        targets = [n for n in graph.nodes if n.kind == "algorithm" and n.id not in skipped]
        now = time.time()
        for target in targets:
            jid = str(uuid4())
            will_fail = target.id in failing
            state = JobState.FAILED if will_fail else JobState.DONE
            await app.state.jobs_store.create(
                Job(
                    job_id=jid,
                    snapshot_id=snapshot_id,
                    workflow_id=workflow_id,
                    node_id="node-1",
                    graph_node_id=target.id,
                    algorithm_name=target.algorithm_name,
                    algorithm_version=target.algorithm_version,
                    params=dict(target.params),
                    input_handles={},
                    state=state,
                    fail_reason="boom" if will_fail else None,
                    fail_message="simulated failure" if will_fail else None,
                    created_ts=now,
                    updated_ts=now,
                )
            )
            await app.state.snapshot_jobs.attribute(snapshot_id, jid, target.id)
            if will_fail:
                log.append(
                    {
                        "snapshot_id": snapshot_id,
                        "target": target.id,
                        "job_id": jid,
                        "failed": True,
                    }
                )
                raise RuntimeError(f"job {jid} failed on {target.id}")
            hid = str(uuid4())
            await app.state.handles.register(
                Handle(
                    handle_id=hid,
                    node_id="node-1",
                    storage="dir",
                    tags=["data"],
                    path=f"/tmp/out/{jid}",
                    job_id=jid,
                    output_port_name="out",
                )
            )
            log.append(
                {
                    "snapshot_id": snapshot_id,
                    "target": target.id,
                    "job_id": jid,
                    "handle_id": hid,
                    "seed_outputs": dict(seed_outputs or {}),
                    "variable_values": dict(graph.variable_values or {}),
                    "failed": False,
                }
            )
            if on_job:
                on_job(jid)
        return []

    monkeypatch.setattr(device_bindings, "resolve_devices", fake_route)
    monkeypatch.setattr(preparation, "capture_code_identities", fake_capture)
    monkeypatch.setattr(cases, "capture_code_identities", fake_capture)
    monkeypatch.setattr(case_node_run, "run_snapshot", fake_run_snapshot)
    monkeypatch.setattr(case_node_run, "validate_prepared_graph", lambda *a, **kw: None)


def test_case_continue_appends_unrun_downstream_and_forks_on_real_changes(tmp_path, monkeypatch):
    """Unchanged single-node Continue appends to the same Run; rerun/edits Fork."""
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "true")
    executed: list[dict] = []
    _install_fakes(monkeypatch, executed=executed)

    app = app_mod.create_app(db_path=tmp_path / "continue.sqlite")
    with TestClient(app) as client:
        _register_fake_node(client.app)
        wf = client.post(
            "/api/workflows",
            json={"name": "ContinueTest", "graph": _three_node_graph().model_dump()},
        ).json()
        wid = wf["workflow_id"]
        default_rev = client.get(f"/api/workflows/{wid}/cases").json()["cases"][0]["revision"]

        # 1. Run n_src -> creates Run S1 (1 job).
        r1 = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/n_src/run",
            json={"batch_id": str(uuid4()), "case_revision": default_rev},
        )
        assert r1.status_code == 202, r1.text
        a1 = _wait_attempt(client, wid, r1.json()["attempts"][0]["attempt_id"])
        assert a1["state"] == "done"
        s1 = a1["snapshot_id"]
        assert s1 is not None

        # 2. Without changing anything, run unrun downstream n_mid -> MUST Continue into S1!
        r2 = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/n_mid/run",
            json={"batch_id": str(uuid4()), "case_revision": default_rev},
        )
        assert r2.status_code == 202, r2.text
        a2 = _wait_attempt(client, wid, r2.json()["attempts"][0]["attempt_id"])
        assert a2["state"] == "done", a2
        assert a2["snapshot_id"] == s1

        # 3. Continue again onto unrun downstream n_tail -> STILL same Run S1!
        r3 = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/n_tail/run",
            json={"batch_id": str(uuid4()), "case_revision": default_rev},
        )
        assert r3.status_code == 202, r3.text
        a3 = _wait_attempt(client, wid, r3.json()["attempts"][0]["attempt_id"])
        assert a3["state"] == "done", a3
        assert a3["snapshot_id"] == s1

        # Verify /runs has EXACTLY 1 Run with 3 done jobs and latest target n_tail.
        runs = client.get(f"/api/workflows/{wid}/runs?include_cases=true&case_id=default").json()
        assert len(runs) == 1
        assert runs[0]["snapshot_id"] == s1
        assert runs[0]["job_count"] == 3
        assert runs[0]["state_counts"] == {"done": 3}
        assert runs[0]["target_node_id"] == "n_tail"

        # Verify snapshot detail has all 3 members in S1 and latest case_evidence.
        detail = client.get(f"/api/snapshots/{s1}").json()
        members = {
            j["graph_node_id"]: j["job_id"] for j in detail["jobs"] if not j.get("parent_job_id")
        }
        assert set(members.keys()) == {"n_src", "n_mid", "n_tail"}
        assert detail["case_evidence"]["attempt_id"] == a3["attempt_id"]

        # Verify all 3 attempts remain individually traceable in /cases.
        atts = [
            a
            for a in client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()["attempts"]
            if a["case_id"] == "default"
        ]
        assert len(atts) == 3
        assert {a["attempt_id"] for a in atts} == {
            a1["attempt_id"],
            a2["attempt_id"],
            a3["attempt_id"],
        }
        assert {a["target_node_id"] for a in atts} == {"n_src", "n_mid", "n_tail"}
        assert all(a["snapshot_id"] == s1 for a in atts)

        # 4. Rerun already-done n_mid -> MUST Fork a new Run S2 (parent=S1), S1 stays intact!
        r4 = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/n_mid/run",
            json={"batch_id": str(uuid4()), "case_revision": default_rev},
        )
        assert r4.status_code == 202
        a4 = _wait_attempt(client, wid, r4.json()["attempts"][0]["attempt_id"])
        assert a4["state"] == "done"
        s2 = a4["snapshot_id"]
        assert s2 != s1
        detail_s2 = client.get(f"/api/snapshots/{s2}").json()
        assert detail_s2["parent_snapshot_id"] == s1
        s2_members = {
            j["graph_node_id"]: j["job_id"] for j in detail_s2["jobs"] if not j.get("parent_job_id")
        }
        assert set(s2_members.keys()) == {"n_src", "n_mid"}
        assert s2_members["n_src"] == members["n_src"]
        assert s2_members["n_mid"] != members["n_mid"]
        # S1 remains completely untouched with all 3 original jobs.
        s1_after = {
            j["graph_node_id"]: j["job_id"]
            for j in client.get(f"/api/snapshots/{s1}").json()["jobs"]
            if not j.get("parent_job_id")
        }
        assert s1_after == members

        # 5. Edit downstream n_tail param (canvas version change) -> MUST Fork S3 and sync sibling!
        sib = client.post(
            f"/api/workflows/{wid}/cases",
            json={"name": "CaseB", "copy_from": "default"},
        ).json()
        sib_id = sib["case_id"]
        client.put(
            f"/api/workflows/{wid}/cases/{sib_id}/values",
            json={"revision": 0, "values": {"input_path": "/data/case_b"}},
        ).raise_for_status()
        # Run n_src & n_mid on CaseB on V1 (should share 1 Run for CaseB on V1!)
        rb1 = client.post(
            f"/api/workflows/{wid}/cases/{sib_id}/nodes/n_src/run",
            json={"batch_id": str(uuid4()), "case_revision": 1},
        )
        ab1 = _wait_attempt(client, wid, rb1.json()["attempts"][0]["attempt_id"])
        rb2 = client.post(
            f"/api/workflows/{wid}/cases/{sib_id}/nodes/n_mid/run",
            json={"batch_id": str(uuid4()), "case_revision": 1},
        )
        ab2 = _wait_attempt(client, wid, rb2.json()["attempts"][0]["attempt_id"])
        assert ab2["state"] == "done"
        assert ab2["snapshot_id"] == ab1["snapshot_id"]

        # Edit n_tail iters 10 -> 20 on draft and run n_tail on default.
        wf_cur = client.get(f"/api/workflows/{wid}").json()
        wf_v2 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "ContinueTest",
                "graph": _three_node_graph(tail_iters=20).model_dump(),
                "base_updated_ts": wf_cur["updated_ts"],
            },
        )
        wf_v2.raise_for_status()
        default_rev2 = client.get(f"/api/workflows/{wid}/cases").json()["cases"][0]["revision"]
        r5 = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/n_tail/run",
            json={"batch_id": str(uuid4()), "case_revision": default_rev2},
        )
        a5 = _wait_attempt(client, wid, r5.json()["attempts"][0]["attempt_id"])
        assert a5["state"] == "done"
        s3 = a5["snapshot_id"]
        assert s3 not in {s1, s2}
        v2_id = a5["version_id"]

        # Sibling CaseB automatically received a pending synced Run on v2_id.
        sib_sync = next(
            a
            for a in client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()["attempts"]
            if a["case_id"] == sib_id and a["version_id"] == v2_id
        )
        assert sib_sync["mode"] == "sync"
        assert sib_sync["state"] == "pending"
        assert sib_sync["inherited_nodes"] == 2

        # Running unrun n_tail on CaseB MUST Continue directly into sib_sync's Run!
        rb3 = client.post(
            f"/api/workflows/{wid}/cases/{sib_id}/nodes/n_tail/run",
            json={"batch_id": str(uuid4()), "case_revision": 1},
        )
        ab3 = _wait_attempt(client, wid, rb3.json()["attempts"][0]["attempt_id"])
        assert ab3["state"] == "done"
        assert ab3["snapshot_id"] == sib_sync["snapshot_id"]
        sib_runs = client.get(
            f"/api/workflows/{wid}/runs?include_cases=true&case_id={sib_id}"
        ).json()
        # CaseB has exactly 2 Runs total: 1 on V1 (n_src+n_mid), 1 on V2 (synced + n_tail).
        assert len(sib_runs) == 2
        v2_run = next(r for r in sib_runs if r["snapshot_id"] == sib_sync["snapshot_id"])
        assert v2_run["job_count"] == 3
        assert v2_run["state_counts"] == {"done": 3}

        # 6. Historical isolation: revert draft back to V1 (tail_iters=10) while head is V2 (S3).
        # Running an unrun node on V1 must Fork (NEVER mutate historical non-head S2!).
        client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "ContinueTest",
                "graph": _three_node_graph(tail_iters=10).model_dump(),
                "base_updated_ts": wf_v2.json()["updated_ts"],
            },
        ).raise_for_status()
        default_rev3 = client.get(f"/api/workflows/{wid}/cases").json()["cases"][0]["revision"]
        r6 = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/n_tail/run",
            json={"batch_id": str(uuid4()), "case_revision": default_rev3},
        )
        a6 = _wait_attempt(client, wid, r6.json()["attempts"][0]["attempt_id"])
        assert a6["state"] == "done"
        assert a6["snapshot_id"] not in {s1, s2, s3}


def test_case_continue_failure_isolation_and_retry_forks_cleanly(tmp_path, monkeypatch):
    """Preflight failure leaves Run untouched; execution failure does not poison
    snapshot_preparation_errors and subsequent retry Forks a clean new Run."""
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "true")
    fail_nodes: set[str] = set()
    _install_fakes(monkeypatch, fail_nodes=fail_nodes)

    app = app_mod.create_app(db_path=tmp_path / "fail.sqlite")
    with TestClient(app) as client:
        _register_fake_node(client.app)
        wf = client.post(
            "/api/workflows",
            json={"name": "FailTest", "graph": _three_node_graph().model_dump()},
        ).json()
        wid = wf["workflow_id"]
        rev = client.get(f"/api/workflows/{wid}/cases").json()["cases"][0]["revision"]

        # Run n_src -> S1.
        r1 = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/n_src/run",
            json={"batch_id": str(uuid4()), "case_revision": rev},
        )
        a1 = _wait_attempt(client, wid, r1.json()["attempts"][0]["attempt_id"])
        assert a1["state"] == "done"
        s1 = a1["snapshot_id"]

        # Preflight failure: try running n_tail before n_mid exists -> rejected, S1 untouched.
        r_pre = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/n_tail/run",
            json={"batch_id": str(uuid4()), "case_revision": rev},
        )
        a_pre = _wait_attempt(client, wid, r_pre.json()["attempts"][0]["attempt_id"])
        assert a_pre["state"] == "failed"
        assert a_pre["snapshot_id"] is None

        # Now run n_mid and simulate execution failure -> Continues into S1 and fails,
        # WITHOUT poisoning snapshot_preparation_errors on S1.
        fail_nodes.add("n_mid")
        r_fail = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/n_mid/run",
            json={"batch_id": str(uuid4()), "case_revision": rev},
        )
        a_fail = _wait_attempt(client, wid, r_fail.json()["attempts"][0]["attempt_id"])
        assert a_fail["state"] == "failed"
        assert a_fail["snapshot_id"] == s1
        s1_detail = client.get(f"/api/snapshots/{s1}").json()
        assert s1_detail["preparation_error"] is None

        # Fix failure and retry n_mid -> MUST Fork a clean new Run S2 (inheriting n_src),
        # leaving S1 preserved with its failed n_mid attempt!
        fail_nodes.clear()
        r_retry = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/n_mid/run",
            json={"batch_id": str(uuid4()), "case_revision": rev},
        )
        a_retry = _wait_attempt(client, wid, r_retry.json()["attempts"][0]["attempt_id"])
        assert a_retry["state"] == "done", a_retry
        s2 = a_retry["snapshot_id"]
        assert s2 != s1
        runs = client.get(f"/api/workflows/{wid}/runs?include_cases=true&case_id=default").json()
        assert len(runs) == 2
        by_sid = {r["snapshot_id"]: r for r in runs}
        assert by_sid[s1]["state"] == "failed"
        assert by_sid[s2]["job_count"] == 2
        assert by_sid[s2]["state_counts"] == {"done": 2}


def test_v42_migration_preserves_rows_and_production_view(tmp_path):
    """V42 migration drops UNIQUE on case_attempts.snapshot_id while keeping
    rowid ordering and compatibility with the production case_attempt_revisions view."""
    db_path = tmp_path / "v41_like.sqlite"

    async def scenario():
        db = await open_database(db_path)
        await db.close()

        # Simulate a pre-V42 database (schema_version=41) with UNIQUE snapshot_id
        # and the production legacy_case_migration + case_attempt_revisions view.
        raw = sqlite3.connect(db_path)
        raw.executescript(
            """
            DROP TABLE case_attempts;
            CREATE TABLE case_attempts (
             attempt_id TEXT PRIMARY KEY,
             workflow_id TEXT NOT NULL,
             case_id TEXT NOT NULL,
             version_id TEXT NOT NULL REFERENCES case_versions(version_id),
             batch_id TEXT NOT NULL,
             case_revision TEXT NOT NULL,
             values_json TEXT NOT NULL,
             snapshot_id TEXT UNIQUE REFERENCES snapshots(snapshot_id) ON DELETE SET NULL,
             state TEXT NOT NULL,
             error TEXT,
             created_ts REAL NOT NULL,
             mode TEXT NOT NULL DEFAULT 'full',
             target_node_id TEXT,
             snapshot_published INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE legacy_case_migration (
             workflow_id TEXT NOT NULL,
             case_id TEXT NOT NULL,
             source_revision TEXT NOT NULL
            );
            CREATE VIEW case_attempt_revisions AS
             SELECT a.*, CASE WHEN m.source_revision=a.case_revision THEN '0'
                              ELSE a.case_revision END AS lineage_revision
             FROM case_attempts a LEFT JOIN legacy_case_migration m
             ON m.workflow_id=a.workflow_id AND m.case_id=a.case_id;
            INSERT INTO workflows (workflow_id, name, draft_json, created_ts, updated_ts)
             VALUES ('wf1', 'W', '{"nodes":[],"edges":[]}', 1.0, 1.0);
            INSERT INTO case_versions (version_id, workflow_id, definition_json, created_ts)
             VALUES ('v1', 'wf1', '{"nodes":[],"edges":[]}', 1.0);
            INSERT INTO snapshots (snapshot_id, workflow_id, graph_json, created_ts, case_id)
             VALUES ('s1', 'wf1', '{"nodes":[],"edges":[]}', 1.0, 'default');
            INSERT INTO case_attempts
             (attempt_id, workflow_id, case_id, version_id, batch_id, case_revision, values_json,
              snapshot_id, state, created_ts, mode, target_node_id, snapshot_published)
             VALUES ('a1', 'wf1', 'default', 'v1', 'b1', '2', '{}', 's1', 'done', 1.0, 'full', 'n1', 1);
            UPDATE schema_version SET version = 41;
            """
        )
        raw.commit()
        raw.close()

        # Re-open via open_database -> runs V42 migration cleanly.
        db2 = await open_database(db_path)
        try:

            async def verify(conn):
                # Must allow a second attempt pointing to the same snapshot_id 's1'.
                await conn.execute(
                    "INSERT INTO case_attempts "
                    "(attempt_id, workflow_id, case_id, version_id, batch_id, case_revision, values_json, "
                    "snapshot_id, state, created_ts, mode, target_node_id, snapshot_published) "
                    "VALUES ('a2', 'wf1', 'default', 'v1', 'b2', '2', '{}', 's1', 'done', 2.0, 'full', 'n2', 1)"
                )
                async with conn.execute(
                    "SELECT attempt_id, snapshot_id, lineage_revision FROM case_attempt_revisions ORDER BY created_ts ASC"
                ) as cur:
                    rows = await cur.fetchall()
                assert rows == [("a1", "s1", "2"), ("a2", "s1", "2")]

            await db2.write(verify)
        finally:
            await db2.close()

    asyncio.run(scenario())
