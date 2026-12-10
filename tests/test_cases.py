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
