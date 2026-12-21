"""Candidate V39-schema integration tests covering Portals + IF refresh +
inactive IF manual run + Cases in-place Continue + V42 migration."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from hololab.gateway import app as app_mod
from hololab.gateway.workflows import VariableDeclaration
from hololab.persistence.db import open_database


def _portal_in(nid: str) -> dict:
    return {
        "id": nid,
        "kind": "intrinsic",
        "operation": "portal-in",
        "algorithm_name": "@builtin/portal-in",
        "algorithm_version": "1",
        "position": {"x": 200, "y": 100},
        "params": {},
    }


def _portal_out(nid: str, portal_id: str) -> dict:
    return {
        "id": nid,
        "kind": "intrinsic",
        "operation": "portal-out",
        "algorithm_name": "@builtin/portal-out",
        "algorithm_version": "1",
        "position": {"x": 600, "y": 100},
        "params": {"portal_id": portal_id},
    }


def _wait_attempt(client: TestClient, wid: str, attempt_id: str, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        cases = client.get(f"/api/workflows/{wid}/cases").json()
        att = next((a for a in cases["attempts"] if a["attempt_id"] == attempt_id), None)
        if att and att["state"] in {"done", "failed", "cancelled"}:
            return att
        time.sleep(0.05)
    raise AssertionError(f"Attempt {attempt_id} timed out")


def test_v39_v42_migration_preserves_production_case_attempt_revisions_view(tmp_path: Path):
    """V42 rebuilds case_attempts without breaking V39's case_attempt_revisions view."""
    db_path = tmp_path / "v39_to_v42.sqlite"

    async def scenario():
        db = await open_database(db_path)
        await db.close()

        # Downgrade simulated schema back to V41 with UNIQUE snapshot_id while keeping V39 view
        raw = sqlite3.connect(db_path)
        raw.executescript(
            """
            PRAGMA legacy_alter_table = ON;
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
            PRAGMA legacy_alter_table = OFF;
            DELETE FROM schema_version;
            INSERT INTO schema_version (version) VALUES (41);
            """
        )
        raw.commit()
        raw.close()

        # Re-open -> must apply V42 cleanly and keep case_attempt_revisions view queryable
        db2 = await open_database(db_path)
        async with db2.read() as conn:
            async with conn.execute("SELECT version FROM schema_version") as cur:
                assert (await cur.fetchone())[0] == 42
            async with conn.execute("PRAGMA integrity_check") as cur:
                assert (await cur.fetchone())[0] == "ok"
            async with conn.execute(
                "SELECT attempt_id, lineage_revision FROM case_attempt_revisions LIMIT 1"
            ) as cur:
                await cur.fetchall()
            # Ensure snapshot_id is no longer UNIQUE (allows multi-attempt in-place Continue)
            async with conn.execute(
                "SELECT sql FROM sqlite_master WHERE name='case_attempts'"
            ) as cur:
                ddl = (await cur.fetchone())[0]
            assert "snapshot_id TEXT UNIQUE" not in ddl
        await db2.close()

    asyncio.run(scenario())


def test_v39_cases_continue_portal_if_refresh_and_inactive_manual_run(tmp_path: Path, monkeypatch):
    """End-to-end V39 Case UUID workflow exercising:
    1. Wire Portals (1-in-2-out) routed into & out of IF
    2. IF refresh cache endpoint (V41 case_if_selections)
    3. Single-node run of upstream, then in-place Continue of unrun downstream on SAME snapshot_id (V42!)
    4. Unselected IF branch manual single-node run (if-inactive-runnable)
    5. Zero jobs dispatched for portals or IF; identical handle_id passed through portals.
    """
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "true")

    from tests.test_portals import _install_mock_node, _portal_catalog

    app = app_mod.create_app(db_path=tmp_path / "v39_combo.sqlite")
    catalog = _portal_catalog()

    with TestClient(app) as client:
        executed_jobs = _install_mock_node(app, tmp_path, catalog, monkeypatch, case_reuse=True)

        graph = {
            "variables": {
                "use_primary": VariableDeclaration(type="bool", default=True).model_dump(),
            },
            "nodes": [
                {
                    "id": "src_a",
                    "kind": "algorithm",
                    "algorithm_name": "test/img-cam-src",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {"seed": 1},
                },
                {
                    "id": "src_b",
                    "kind": "algorithm",
                    "algorithm_name": "test/img-cam-src-alt",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {"seed": 2},
                },
                _portal_in("pin_a"),
                _portal_out("pout_a", "pin_a"),
                {
                    "id": "if_sel",
                    "kind": "intrinsic",
                    "operation": "if",
                    "algorithm_name": "@builtin/if",
                    "algorithm_version": "1",
                    "params": {"condition": "use_primary == True"},
                },
                _portal_in("pin_out"),
                _portal_out("pout_1", "pin_out"),
                _portal_out("pout_2", "pin_out"),
                {
                    "id": "ca",
                    "kind": "algorithm",
                    "algorithm_name": "test/cam-consumer-a",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {"tag": "a"},
                },
                {
                    "id": "cb",
                    "kind": "algorithm",
                    "algorithm_name": "test/cam-consumer-b",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "params": {"tag": "b"},
                },
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "src_a",
                    "sourceHandle": "frames",
                    "target": "pin_a",
                    "targetHandle": "in",
                },
                {
                    "id": "e2",
                    "source": "pout_a",
                    "sourceHandle": "out",
                    "target": "if_sel",
                    "targetHandle": "true",
                },
                {
                    "id": "e3",
                    "source": "src_b",
                    "sourceHandle": "frames",
                    "target": "if_sel",
                    "targetHandle": "false",
                },
                {
                    "id": "e4",
                    "source": "if_sel",
                    "sourceHandle": "out",
                    "target": "pin_out",
                    "targetHandle": "in",
                },
                {
                    "id": "e5",
                    "source": "pout_1",
                    "sourceHandle": "out",
                    "target": "ca",
                    "targetHandle": "frames",
                },
                {
                    "id": "e6",
                    "source": "pout_2",
                    "sourceHandle": "out",
                    "target": "cb",
                    "targetHandle": "frames",
                },
            ],
        }
        r = client.post("/api/workflows", json={"name": "v39-combo", "graph": graph})
        assert r.status_code == 200, r.text
        wid = r.json()["workflow_id"]

        # V39 creates a real UUID Case 1 row (no synthetic "default")
        cases_resp = client.get(f"/api/workflows/{wid}/cases").json()
        assert len(cases_resp["cases"]) == 1
        case_id = cases_resp["cases"][0]["case_id"]
        case_rev = cases_resp["cases"][0]["revision"]
        assert case_id != "default"

        # 1. IF refresh cache endpoint works on V39 Case UUID
        r_ref = client.post(
            f"/api/workflows/{wid}/cases/{case_id}/nodes/if_sel/refresh-selection",
            json={
                "condition": "use_primary == True",
                "variables": graph["variables"],
                "variable_values": {"use_primary": True},
            },
        )
        assert r_ref.status_code == 200, r_ref.text
        body = r_ref.json()
        assert body["decision"]["selected_port"] == "true"

        # 2. Single-node run src_a -> creates snapshot S1
        r1 = client.post(
            f"/api/workflows/{wid}/cases/{case_id}/nodes/src_a/run",
            json={"batch_id": str(uuid4()), "case_revision": case_rev},
        )
        assert r1.status_code == 202, r1.text
        a1 = _wait_attempt(client, wid, r1.json()["attempts"][0]["attempt_id"])
        assert a1["state"] == "done", a1
        s1 = a1["snapshot_id"]
        assert s1

        # 3. Single-node run ca (unrun downstream through portal + IF + portal!) -> MUST IN-PLACE CONTINUE onto S1!
        r2 = client.post(
            f"/api/workflows/{wid}/cases/{case_id}/nodes/ca/run",
            json={"batch_id": str(uuid4()), "case_revision": case_rev},
        )
        assert r2.status_code == 202, r2.text
        a2 = _wait_attempt(client, wid, r2.json()["attempts"][0]["attempt_id"])
        assert a2["state"] == "done", a2
        assert a2["snapshot_id"] == s1, (
            f"Expected in-place Continue on {s1}, got {a2['snapshot_id']}"
        )

        # 4. Single-node run cb (2nd portal-out consumer!) -> ALSO IN-PLACE CONTINUES onto S1!
        r3 = client.post(
            f"/api/workflows/{wid}/cases/{case_id}/nodes/cb/run",
            json={"batch_id": str(uuid4()), "case_revision": case_rev},
        )
        assert r3.status_code == 202, r3.text
        a3 = _wait_attempt(client, wid, r3.json()["attempts"][0]["attempt_id"])
        assert a3["state"] == "done", a3
        assert a3["snapshot_id"] == s1, (
            f"Expected in-place Continue on {s1}, got {a3['snapshot_id']}"
        )

        # 5. Unselected IF branch manual single-node run: src_b sits on false branch while use_primary=True!
        r4 = client.post(
            f"/api/workflows/{wid}/cases/{case_id}/nodes/src_b/run",
            json={"batch_id": str(uuid4()), "case_revision": case_rev},
        )
        assert r4.status_code == 202, r4.text
        a4 = _wait_attempt(client, wid, r4.json()["attempts"][0]["attempt_id"])
        assert a4["state"] == "done", a4
        assert a4["snapshot_id"] == s1

        # 6. Verify ZERO portal/IF jobs were dispatched, and ca & cb received src_a's EXACT handle!
        assert len(executed_jobs) == 4, executed_jobs
        snap = client.get(f"/api/snapshots/{s1}").json()
        by_node = {j["graph_node_id"]: j for j in snap["jobs"]}
        assert set(by_node.keys()) == {"src_a", "ca", "cb", "src_b"}, set(by_node.keys())
        src_a_handle = by_node["src_a"]["output_handles"]["frames"]
        assert by_node["ca"]["input_handles"]["frames"] == src_a_handle
        assert by_node["cb"]["input_handles"]["frames"] == src_a_handle
        for portal_id in ("pin_a", "pout_a", "pin_out", "pout_1", "pout_2", "if_sel"):
            assert portal_id not in by_node
