from __future__ import annotations

import asyncio
import time
from uuid import uuid4

from fastapi.testclient import TestClient

from hololab.gateway.app import create_app
from hololab.gateway.workflows import WorkflowGraph, WorkflowStore
from hololab.persistence.db import open_database


def test_gateway_restart_recovers_case_admission(tmp_path, monkeypatch):
    """Committed queue records outlive their HTTP handler and gateway instance."""
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    path = tmp_path / "cases.sqlite"
    queued, interrupted, batch = (str(uuid4()) for _ in range(3))
    case_definition = WorkflowGraph(
        nodes=[
            {
                "id": "missing-node",
                "algorithm_name": "community/cases-local-check",
                "algorithm_version": "0.0.1",
                "position": {"x": 0, "y": 0},
            }
        ]
    )

    async def seed():
        db = await open_database(path)
        try:
            store = WorkflowStore(db)
            workflow = await store.save_draft(
                workflow_id=None, name="Case restart", graph=case_definition
            )

            async def write(conn):
                now = time.time()
                await conn.execute(
                    "INSERT INTO case_versions (version_id,workflow_id,definition_json,created_ts)"
                    " VALUES ('version',?,?,?)",
                    (workflow.workflow_id, case_definition.model_dump_json(), now),
                )
                for aid, case, state in (
                    (queued, "default", "queued"),
                    (interrupted, "existing", "running"),
                ):
                    await conn.execute(
                        "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,"
                        "batch_id,case_revision,values_json,state,created_ts) "
                        "VALUES (?,?,?,'version',?,'1','{}',?,?)",
                        (aid, workflow.workflow_id, case, batch, state, now),
                    )

            await db.write(write)
            return workflow.workflow_id
        finally:
            await db.close()

    workflow_id = asyncio.run(seed())
    with TestClient(create_app(db_path=path)) as client:
        deadline = time.monotonic() + 5
        states = {}
        while time.monotonic() < deadline:
            response = client.get(f"/api/workflows/{workflow_id}/cases")
            response.raise_for_status()
            states = {a["attempt_id"]: a["state"] for a in response.json()["attempts"]}
            if states.get(queued) == "failed":
                break
            time.sleep(0.05)
        # The queued item was picked up after restart and attempted against
        # the real (empty) node inventory. An ambiguous live attempt never
        # launches a second copy of itself.
        assert states == {queued: "failed", interrupted: "interrupted"}
        assert client.get(f"/api/workflows/{workflow_id}/runs").json() == []


def test_case_manual_restart_only_checks_target(tmp_path, monkeypatch):
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    path = tmp_path / "manual-cases.sqlite"
    graph = WorkflowGraph(
        nodes=[
            {
                "id": name,
                "algorithm_name": "community/cases-local-check",
                "algorithm_version": "0.0.1",
                "position": {"x": 0, "y": 0},
            }
            for name in ("source", "consumer")
        ]
    )

    async def seed():
        db = await open_database(path)
        try:
            store = WorkflowStore(db)
            workflow = await store.save_draft(workflow_id=None, name="Manual recovery", graph=graph)
            wid = workflow.workflow_id
            now = time.time()

            async def attempts(conn):
                await conn.execute(
                    "INSERT INTO case_versions (version_id,workflow_id,definition_json,created_ts)"
                    " VALUES ('version',?,?,?)",
                    (wid, graph.model_dump_json(), now),
                )
                for aid, case_id, target in (
                    ("complete", "alpha", "source"),
                    ("missing", "beta", "consumer"),
                ):
                    await conn.execute(
                        "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,"
                        "batch_id,case_revision,values_json,state,created_ts,target_node_id,snapshot_published)"
                        " VALUES (?,?,?,'version','batch','1','{}','running',?,?,1)",
                        (aid, wid, case_id, now, target),
                    )

            await db.write(attempts)
            for aid, cid in (("complete", "alpha"), ("missing", "beta")):
                snap = await store.create_snapshot(
                    workflow_id=wid, graph=graph, case_attempt=(aid, cid)
                )

                async def job(conn, jid=f"{aid}-source", sid=snap.snapshot_id):
                    await conn.execute(
                        "INSERT INTO jobs (job_id,node_id,algorithm_name,algorithm_version,params_json,"
                        "input_handles_json,state,created_ts,updated_ts,workflow_id,snapshot_id,graph_node_id)"
                        " VALUES (?,'node','community/cases-local-check','0.0.1','{}','{}','done',?,?,?,?,'source')",
                        (jid, now, now, wid, sid),
                    )
                    await conn.execute(
                        "INSERT INTO snapshot_jobs (snapshot_id,job_id,graph_node_id) VALUES (?,?,'source')",
                        (sid, jid),
                    )

                await db.write(job)

            return wid
        finally:
            await db.close()

    wid = asyncio.run(seed())
    with TestClient(create_app(db_path=path)) as client:
        attempts = client.get(f"/api/workflows/{wid}/cases").json()["attempts"]
        assert {a["attempt_id"]: a["state"] for a in attempts} == {
            "complete": "done",
            "missing": "interrupted",
        }
        runs = client.get(f"/api/workflows/{wid}/runs?include_cases=true").json()
        assert {r["case_id"]: r["state"] for r in runs} == {
            "alpha": "partial",
            "beta": "interrupted",
        }


def test_case_admission_reuses_matching_frozen_recipe_and_scopes_strict_checks(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from hololab.gateway import cases, device_bindings
    from hololab.gateway.cases import case_recipe_key

    graph = WorkflowGraph(nodes=[
        {"id": nid, "algorithm_name": f"demo/{nid}", "algorithm_version": "0.1.0"}
        for nid in ("target", "retired")
    ])
    calls = []
    wanted_sha = "a" * 64

    async def route(app, graph, *, required=None, **kwargs):
        calls.append(("route", required))
        if required is None:
            raise ValueError("retired package missing")
        graph.nodes[0].assigned_node_id = "node"
        return {"revision": 0}

    async def capture(app, graph, *, required=None):
        calls.append(("identity", required))
        for node in graph.nodes:
            if node.id in (required or ()):
                node.code_identity = {"sha256": wanted_sha}

    monkeypatch.setattr(device_bindings, "resolve_devices", route)
    monkeypatch.setattr(cases, "capture_code_identities", capture)

    async def exercise():
        db = await open_database(tmp_path / "scoped.sqlite")
        try:
            app = SimpleNamespace(state=SimpleNamespace(db=db, registry=SimpleNamespace(catalog_json=lambda: [])))
            draft = await WorkflowStore(db).save_draft(workflow_id=None, name="Scoped", graph=graph)
            old = graph.model_copy(deep=True)
            old.nodes[0].assigned_node_id = "node"
            old.nodes[0].code_identity = {"sha256": wanted_sha}
            old.nodes[1].code_identity = {"sha256": "b" * 64}
            assert case_recipe_key(old) == case_recipe_key(graph)
            await db.write(lambda conn: conn.execute(
                "INSERT INTO case_versions (version_id,workflow_id,definition_json,created_ts) VALUES (?,?,?,?)",
                ("old", draft.workflow_id, old.model_dump_json(), 1),
            ))
            result = await cases.frozen_definition(app, draft.workflow_id, draft, None, target="target")
            assert result.version_id == "old" and result.stored
            assert result.graph.nodes[1].code_identity == old.nodes[1].code_identity
            assert calls == [("route", {"target"}), ("identity", {"target"})]
            calls.clear()
            try:
                await cases.frozen_definition(app, draft.workflow_id, draft, None)
            except ValueError as error:
                assert str(error) == "retired package missing"
            else:
                raise AssertionError("whole-graph admission must still reject the missing Pack")
            assert calls == [("route", None)]
        finally:
            await db.close()

    asyncio.run(exercise())
