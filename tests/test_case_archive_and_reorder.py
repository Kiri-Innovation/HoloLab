from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from uuid import uuid4

from fastapi.testclient import TestClient

from hololab.gateway.app import create_app
from hololab.gateway.workflows import WorkflowGraph, WorkflowStore
from hololab.persistence.db import open_database
from hololab.persistence.migrations import MIGRATIONS


def _simple_graph() -> WorkflowGraph:
    return WorkflowGraph(
        variables={
            "x": {"type": "int", "default": 1, "case_value_key": "k-x"},
        },
        nodes=[
            {
                "id": "n1",
                "algorithm_name": "community/demo",
                "algorithm_version": "0.0.1",
                "position": {"x": 0, "y": 0},
                "params": {},
                "param_bindings": {"x": "x"},
            }
        ],
    )


def test_v42_to_v43_migration_preserves_cases_and_history(tmp_path, monkeypatch):
    """Upgrading a pre-V43 database adds archived_ts cleanly without losing any rows."""
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "1")
    db_path = tmp_path / "legacy-v42.sqlite"

    # Build a DB through V42 only (simulate pre-V43 production schema).
    async def build_v42():
        db = await open_database(db_path)
        try:
            store = WorkflowStore(db)
            wf = await store.save_draft(workflow_id=None, name="Legacy", graph=_simple_graph())
            wid = wf.workflow_id

            async def downgrade_to_v42(conn):
                # Recreate workflow_cases without archived_ts and set schema_version=42.
                rows = await conn.execute_fetchall(
                    "SELECT case_id, workflow_id, name, values_json, revision, position FROM workflow_cases"
                )
                await conn.execute("PRAGMA foreign_keys = OFF")
                await conn.execute("DROP INDEX IF EXISTS idx_workflow_cases_active")
                await conn.execute("DROP TABLE workflow_cases")
                await conn.execute(
                    """CREATE TABLE workflow_cases (
                        case_id TEXT NOT NULL,
                        workflow_id TEXT NOT NULL REFERENCES workflows(workflow_id) ON DELETE CASCADE,
                        name TEXT NOT NULL,
                        values_json TEXT NOT NULL,
                        revision INTEGER NOT NULL DEFAULT 0,
                        position INTEGER NOT NULL,
                        PRIMARY KEY (workflow_id, case_id),
                        UNIQUE (workflow_id, name),
                        UNIQUE (workflow_id, position)
                    )"""
                )
                await conn.executemany("INSERT INTO workflow_cases VALUES (?, ?, ?, ?, ?, ?)", rows)
                await conn.execute("DELETE FROM schema_version")
                await conn.execute("INSERT INTO schema_version (version) VALUES (42)")
                await conn.execute("PRAGMA foreign_keys = ON")

            await db.write(downgrade_to_v42)
            return wid
        finally:
            await db.close()

    wid = asyncio.run(build_v42())

    # Confirm it is truly V42 without archived_ts.
    raw = sqlite3.connect(db_path)
    cols_before = [r[1] for r in raw.execute("PRAGMA table_info(workflow_cases)")]
    ver_before = raw.execute("SELECT version FROM schema_version").fetchone()[0]
    raw.close()
    assert ver_before == 42
    assert "archived_ts" not in cols_before

    # Opening via gateway applies V43 automatically.
    with TestClient(create_app(db_path=db_path)) as client:
        resp = client.get(f"/api/workflows/{wid}/cases")
        assert resp.status_code == 200, resp.text
        assert len(resp.json()["cases"]) == 1

    raw = sqlite3.connect(db_path)
    cols_after = [r[1] for r in raw.execute("PRAGMA table_info(workflow_cases)")]
    ver_after = raw.execute("SELECT version FROM schema_version").fetchone()[0]
    archived_vals = [r[0] for r in raw.execute("SELECT archived_ts FROM workflow_cases")]
    raw.close()
    assert ver_after == MIGRATIONS[-1][0]
    assert "archived_ts" in cols_after
    assert archived_vals == [None]


def test_case_archive_preserves_history_and_supports_restore(tmp_path, monkeypatch):
    """Archiving hides a Case from active lists while keeping all runs, snapshots, jobs, and restore."""
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "1")
    db_path = tmp_path / "archive.sqlite"

    async def seed():
        db = await open_database(db_path)
        try:
            store = WorkflowStore(db)
            wf = await store.save_draft(workflow_id=None, name="ArchiveTest", graph=_simple_graph())
            wid = wf.workflow_id

            async def setup_cases(conn):
                # Replace initial seeded case with explicit 'default' + compat link.
                await conn.execute("DELETE FROM workflow_cases WHERE workflow_id=?", (wid,))
                await conn.execute(
                    "INSERT INTO workflow_cases (case_id, workflow_id, name, values_json, revision, position) "
                    "VALUES ('default', ?, 'default_case', '{\"k-x\": 1}', 2, 0)",
                    (wid,),
                )
                await conn.execute(
                    "INSERT INTO workflow_graph_case_compat VALUES (?, 'default', '{\"k-x\": 1}', 2)",
                    (wid,),
                )

            await db.write(setup_cases)
            return wid
        finally:
            await db.close()

    wid = asyncio.run(seed())

    with TestClient(create_app(db_path=db_path)) as client:
        # Create two extra cases via API.
        c_keep = client.post(
            f"/api/workflows/{wid}/cases", json={"name": "keep_case", "copy_from": None}
        ).json()
        c_del = client.post(
            f"/api/workflows/{wid}/cases", json={"name": "delete_me", "copy_from": None}
        ).json()
        cid_keep = c_keep["case_id"]
        cid_del = c_del["case_id"]

        # Seed historical version, attempt, snapshot, job, handle, batch for delete_me.
        ver_id = "ver-hist-1"
        batch_id = str(uuid4())
        attempt_id = str(uuid4())
        job_id = str(uuid4())
        handle_id = str(uuid4())

        async def seed_history():
            db = await open_database(db_path)
            try:
                store = WorkflowStore(db)
                now = time.time()

                async def w1(conn):
                    await conn.execute(
                        "INSERT INTO case_versions (version_id, workflow_id, definition_json, created_ts) "
                        "VALUES (?, ?, ?, ?)",
                        (ver_id, wid, _simple_graph().model_dump_json(), now),
                    )
                    await conn.execute(
                        "INSERT INTO case_attempts (attempt_id, workflow_id, case_id, version_id, batch_id, "
                        "case_revision, values_json, state, created_ts, mode, snapshot_published) "
                        "VALUES (?, ?, ?, ?, ?, '0', '{\"x\": 7}', 'done', ?, 'full', 1)",
                        (attempt_id, wid, cid_del, ver_id, batch_id, now),
                    )
                    await conn.execute(
                        "INSERT INTO case_batches VALUES (?, ?, ?, ?)",
                        (
                            wid,
                            batch_id,
                            json.dumps([ver_id, [cid_del]]),
                            json.dumps(
                                [
                                    {
                                        "case_id": cid_del,
                                        "attempt_id": attempt_id,
                                        "version_id": ver_id,
                                    }
                                ]
                            ),
                        ),
                    )

                await db.write(w1)
                snap_graph = WorkflowGraph(
                    nodes=[
                        {
                            "id": "n1",
                            "algorithm_name": "community/demo",
                            "algorithm_version": "0.0.1",
                            "position": {"x": 0, "y": 0},
                            "params": {"x": 7},
                        }
                    ]
                )
                snap = await store.create_snapshot(
                    workflow_id=wid, graph=snap_graph, case_attempt=(attempt_id, cid_del)
                )

                async def w2(conn):
                    await conn.execute(
                        "INSERT INTO jobs (job_id, node_id, algorithm_name, algorithm_version, params_json, "
                        "input_handles_json, state, created_ts, updated_ts, workflow_id, snapshot_id, graph_node_id) "
                        "VALUES (?, 'node-a', 'community/demo', '0.0.1', '{}', '{}', 'done', ?, ?, ?, ?, 'n1')",
                        (job_id, now, now + 1, wid, snap.snapshot_id),
                    )
                    await conn.execute(
                        "INSERT INTO snapshot_jobs (snapshot_id, job_id, graph_node_id) VALUES (?, ?, 'n1')",
                        (snap.snapshot_id, job_id),
                    )
                    await conn.execute(
                        "INSERT INTO handles (handle_id, node_id, job_id, kind, tags_json, path, size_bytes, created_ts, output_port_name) "
                        "VALUES (?, 'node-a', ?, 'dir', '[\"out\"]', '/tmp/fake', 123, ?, 'out')",
                        (handle_id, job_id, now + 1),
                    )

                await db.write(w2)
                return snap.snapshot_id
            finally:
                await db.close()

        snap_id = asyncio.run(seed_history())

        # Reject deleting default case.
        assert client.delete(f"/api/workflows/{wid}/cases/default").status_code == 409

        # Archive delete_me via official DELETE API.
        del_resp = client.delete(f"/api/workflows/{wid}/cases/{cid_del}")
        assert del_resp.status_code == 200, del_resp.text
        del_body = del_resp.json()
        assert del_body["case_id"] == cid_del
        assert del_body["archived"] is True
        assert del_body["history_preserved"] is True
        assert isinstance(del_body["archived_ts"], float)

        # Double archive returns 409.
        assert client.delete(f"/api/workflows/{wid}/cases/{cid_del}").status_code == 409

        # Normal GET /cases filters out archived case.
        active_cases = client.get(f"/api/workflows/{wid}/cases").json()["cases"]
        assert [c["case_id"] for c in active_cases] == ["default", cid_keep]

        # include_archived=true exposes archived case with archived_ts.
        all_cases = client.get(f"/api/workflows/{wid}/cases?include_archived=true").json()["cases"]
        by_id = {c["case_id"]: c for c in all_cases}
        assert by_id[cid_del]["archived_ts"] is not None
        assert by_id["default"]["archived_ts"] is None

        # Cannot edit, rename, copy_from, or create duplicate name of archived case.
        assert (
            client.patch(
                f"/api/workflows/{wid}/cases/{cid_del}/name", json={"name": "new"}
            ).status_code
            == 409
        )
        assert (
            client.put(
                f"/api/workflows/{wid}/cases/{cid_del}/values", json={"revision": 0, "values": {}}
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/api/workflows/{wid}/cases", json={"name": "clone", "copy_from": cid_del}
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/api/workflows/{wid}/cases", json={"name": "delete_me", "copy_from": None}
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/api/workflows/{wid}/cases/batches",
                json={"batch_id": str(uuid4()), "case_ids": [cid_del], "mode": "full"},
            ).status_code
            == 409
        )

        # Historical queries referencing the archived case MUST continue working!
        runs_all = client.get(f"/api/workflows/{wid}/runs?include_cases=true").json()
        assert any(r["snapshot_id"] == snap_id and r["case_id"] == cid_del for r in runs_all)

        runs_scoped = client.get(f"/api/workflows/{wid}/runs?case_id={cid_del}").json()
        assert [r["snapshot_id"] for r in runs_scoped] == [snap_id]

        snap_detail = client.get(f"/api/snapshots/{snap_id}")
        assert snap_detail.status_code == 200
        assert snap_detail.json()["case_id"] == cid_del

        jobs_scoped = client.get(f"/api/jobs?workflow_id={wid}&case_id={cid_del}").json()
        assert [j["job_id"] for j in jobs_scoped] == [job_id]

        preview = client.get(
            f"/api/workflows/{wid}/cases/previews/{snap_id}"
            f"?case_id={cid_del}&version_id={ver_id}&output_node=n1"
        )
        assert preview.status_code == 200, preview.text
        assert preview.json()["output"]["outputs"] == {"out": handle_id}

        batch_resp = client.get(f"/api/workflows/{wid}/cases/batches/{batch_id}")
        assert batch_resp.status_code == 200
        assert batch_resp.json()["attempts"][0]["case_id"] == cid_del

        # Export v2 contains only active cases.
        exported = client.get(f"/api/workflows/{wid}/content")
        assert exported.status_code == 200
        assert [c["case_id"] for c in exported.json()["cases"]] == ["default", cid_keep]

        # Restore archived case back into visible list with exact state & ID!
        restored = client.post(f"/api/workflows/{wid}/cases/{cid_del}/restore")
        assert restored.status_code == 200, restored.text
        assert restored.json()["archived"] is False
        assert restored.json()["name"] == "delete_me"
        assert client.post(f"/api/workflows/{wid}/cases/{cid_del}/restore").status_code == 409

        active_after = client.get(f"/api/workflows/{wid}/cases").json()["cases"]
        assert [c["case_id"] for c in active_after] == ["default", cid_keep, cid_del]


def test_case_archive_rejects_running_and_last_case(tmp_path, monkeypatch):
    """Cannot archive a Case with active attempts/live jobs, nor the last remaining active Case."""
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "1")
    db_path = tmp_path / "guards.sqlite"

    with TestClient(create_app(db_path=db_path)) as client:
        wf = client.post(
            "/api/workflows",
            json={"name": "Guards", "graph": _simple_graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        c0 = client.get(f"/api/workflows/{wid}/cases").json()["cases"][0]["case_id"]

        # Only 1 active case -> cannot delete last remaining case.
        r_last = client.delete(f"/api/workflows/{wid}/cases/{c0}")
        assert r_last.status_code == 409
        assert "last" in r_last.json()["detail"].lower()

        # Add second case with a queued/running attempt -> cannot delete.
        c1 = client.post(
            f"/api/workflows/{wid}/cases", json={"name": "busy", "copy_from": None}
        ).json()["case_id"]

        async def add_live_attempt():
            db = await open_database(db_path)
            try:
                now = time.time()

                async def w(conn):
                    await conn.execute(
                        "INSERT INTO case_versions (version_id, workflow_id, definition_json, created_ts) "
                        "VALUES ('v-busy', ?, ?, ?)",
                        (wid, _simple_graph().model_dump_json(), now),
                    )
                    await conn.execute(
                        "INSERT INTO case_attempts (attempt_id, workflow_id, case_id, version_id, batch_id, "
                        "case_revision, values_json, state, created_ts) "
                        "VALUES ('att-busy', ?, ?, 'v-busy', 'b-busy', '0', '{}', 'running', ?)",
                        (wid, c1, now),
                    )

                await db.write(w)
            finally:
                await db.close()

        asyncio.run(add_live_attempt())
        r_busy = client.delete(f"/api/workflows/{wid}/cases/{c1}")
        assert r_busy.status_code == 409
        assert (
            "active" in r_busy.json()["detail"].lower()
            or "queued" in r_busy.json()["detail"].lower()
        )


def test_case_reorder_validation_concurrency_persistence_and_isolation(tmp_path, monkeypatch):
    """Reorder persists across restarts, guards concurrency & bad inputs, and isolates workflows."""
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "1")
    db_path = tmp_path / "reorder.sqlite"

    with TestClient(create_app(db_path=db_path)) as client:
        wf_a = client.post(
            "/api/workflows",
            json={"name": "WF-A", "graph": _simple_graph().model_dump(mode="json")},
        ).json()["workflow_id"]
        wf_b = client.post(
            "/api/workflows",
            json={"name": "WF-B", "graph": _simple_graph().model_dump(mode="json")},
        ).json()["workflow_id"]

        a1 = client.get(f"/api/workflows/{wf_a}/cases").json()["cases"][0]["case_id"]
        a2 = client.post(
            f"/api/workflows/{wf_a}/cases", json={"name": "Alpha", "copy_from": None}
        ).json()["case_id"]
        a3 = client.post(
            f"/api/workflows/{wf_a}/cases", json={"name": "Beta", "copy_from": None}
        ).json()["case_id"]
        a4 = client.post(
            f"/api/workflows/{wf_a}/cases", json={"name": "Gamma", "copy_from": None}
        ).json()["case_id"]
        client.put(
            f"/api/workflows/{wf_a}/cases/{a2}/values", json={"revision": 0, "values": {"k-x": 42}}
        )

        b1 = client.get(f"/api/workflows/{wf_b}/cases").json()["cases"][0]["case_id"]
        b2 = client.post(
            f"/api/workflows/{wf_b}/cases", json={"name": "Other", "copy_from": None}
        ).json()["case_id"]

        # Validation errors: duplicate, missing, unknown, empty.
        assert (
            client.put(
                f"/api/workflows/{wf_a}/cases/order", json={"case_ids": [a1, a1, a2, a3]}
            ).status_code
            == 422
        )
        assert (
            client.put(
                f"/api/workflows/{wf_a}/cases/order", json={"case_ids": [a1, a2]}
            ).status_code
            == 422
        )
        assert (
            client.put(
                f"/api/workflows/{wf_a}/cases/order", json={"case_ids": [a1, a2, a3, b1]}
            ).status_code
            == 422
        )
        assert (
            client.put(f"/api/workflows/{wf_a}/cases/order", json={"case_ids": []}).status_code
            == 422
        )

        # Optimistic concurrency guard: stale expected_order -> 409.
        stale = client.put(
            f"/api/workflows/{wf_a}/cases/order",
            json={"case_ids": [a4, a3, a2, a1], "expected_order": [a2, a1, a3, a4]},
        )
        assert stale.status_code == 409

        # Valid reorder succeeds and preserves values & revisions.
        ok = client.put(
            f"/api/workflows/{wf_a}/cases/order",
            json={"case_ids": [a3, a1, a4, a2], "expected_order": [a1, a2, a3, a4]},
        )
        assert ok.status_code == 200, ok.text
        assert [c["case_id"] for c in ok.json()["cases"]] == [a3, a1, a4, a2]
        assert next(c for c in ok.json()["cases"] if c["case_id"] == a2)["values"] == {"k-x": 42}
        assert next(c for c in ok.json()["cases"] if c["case_id"] == a2)["revision"] == 1

        # Mix with archive + reorder + restore: no UNIQUE(workflow_id, position) collision!
        assert client.delete(f"/api/workflows/{wf_a}/cases/{a4}").status_code == 200
        # Including archived ID in reorder -> 409.
        assert (
            client.put(
                f"/api/workflows/{wf_a}/cases/order",
                json={"case_ids": [a3, a1, a4, a2]},
            ).status_code
            == 409
        )
        # Reorder remaining active cases.
        ok2 = client.put(
            f"/api/workflows/{wf_a}/cases/order",
            json={"case_ids": [a2, a3, a1], "expected_order": [a3, a1, a2]},
        )
        assert ok2.status_code == 200, ok2.text
        assert [c["case_id"] for c in ok2.json()["cases"]] == [a2, a3, a1]

        # Workflow B order completely untouched!
        assert [
            c["case_id"] for c in client.get(f"/api/workflows/{wf_b}/cases").json()["cases"]
        ] == [b1, b2]

        # Restore a4 -> appears cleanly without collision; new case also creates cleanly.
        assert client.post(f"/api/workflows/{wf_a}/cases/{a4}/restore").status_code == 200
        a5 = client.post(
            f"/api/workflows/{wf_a}/cases", json={"name": "Delta", "copy_from": None}
        ).json()["case_id"]
        assert [
            c["case_id"] for c in client.get(f"/api/workflows/{wf_a}/cases").json()["cases"]
        ] == [a2, a3, a1, a4, a5]

    # Reopen fresh gateway instance to verify persistence after restart!
    with TestClient(create_app(db_path=db_path)) as client:
        persisted = [
            c["case_id"] for c in client.get(f"/api/workflows/{wf_a}/cases").json()["cases"]
        ]
        assert persisted == [a2, a3, a1, a4, a5]
