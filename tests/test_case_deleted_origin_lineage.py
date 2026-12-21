from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from hololab.gateway import case_node_run, snapshot_delete
from hololab.gateway.case_reuse import CaseReuse
from hololab.gateway.preparation import digest
from hololab.gateway.workflows import WorkflowGraph, WorkflowStore
from hololab.persistence.db import open_database

SRC_SHA = "a" * 64
SIDE_SHA = "b" * 64
DST_SHA = "c" * 64


def _make_graph(*, include_code_sha: bool = True) -> WorkflowGraph:
    return WorkflowGraph(
        nodes=[
            {
                "id": "src",
                "kind": "algorithm",
                "algorithm_name": "demo/src",
                "algorithm_version": "0.1.0",
                "assigned_node_id": "node-1",
                "code_identity": {"sha256": SRC_SHA} if include_code_sha else None,
                "position": {"x": 0, "y": 0},
            },
            {
                "id": "side",
                "kind": "algorithm",
                "algorithm_name": "demo/side",
                "algorithm_version": "0.1.0",
                "assigned_node_id": "node-1",
                "code_identity": {"sha256": SIDE_SHA} if include_code_sha else None,
                "position": {"x": 100, "y": 0},
            },
            {
                "id": "dst",
                "kind": "algorithm",
                "algorithm_name": "demo/dst",
                "algorithm_version": "0.1.0",
                "assigned_node_id": "node-1",
                "code_identity": {"sha256": DST_SHA} if include_code_sha else None,
                "position": {"x": 200, "y": 0},
            },
        ],
        edges=[
            {
                "id": "e-src-side",
                "source": "src",
                "sourceHandle": "out",
                "target": "side",
                "targetHandle": "inp",
            },
            {
                "id": "e-src-dst",
                "source": "src",
                "sourceHandle": "out",
                "target": "dst",
                "targetHandle": "inp",
            },
        ],
    )


class _DummyHub:
    def __init__(self):
        self.case_snapshots: dict[str, str] = {}


class _DummyRegistry:
    def get_session(self, node_id: str):
        return SimpleNamespace(node_id=node_id)


def _patch_case_node_exec(monkeypatch, graph: WorkflowGraph, captured: list[dict]):
    async def fake_prepare(app, g, *, required=None, timing_id=None):
        out = graph.model_copy(deep=True)
        out.variable_values = dict(g.variable_values)
        out.execution = {"prepared_nodes": list(required or ()), "issues": []}
        return out

    def fake_validate(registry, prepared):
        return None

    async def fake_run_snapshot(app, *, snapshot_id, skip_graph_nodes, seed_outputs, **kwargs):
        captured.append(
            {
                "snapshot_id": snapshot_id,
                "skip_graph_nodes": set(skip_graph_nodes),
                "seed_outputs": dict(seed_outputs),
            }
        )

    monkeypatch.setattr(case_node_run, "prepare_execution", fake_prepare)
    monkeypatch.setattr(case_node_run, "validate_prepared_graph", fake_validate)
    monkeypatch.setattr(case_node_run, "run_snapshot", fake_run_snapshot)


async def _seed_case_chain(
    db,
    store: WorkflowStore,
    graph: WorkflowGraph,
    *,
    case_id: str = "default",
    version_id: str = "ver-1",
    revision: str = "0",
    fanout: bool = False,
    record_code_identity: bool = True,
    src_sha: str = SRC_SHA,
    src_alg_version: str = "0.1.0",
):
    now = time.time()
    draft = await store.save_draft(workflow_id=None, name="Lineage test", graph=graph)
    wid = draft.workflow_id

    a_src, a_side = str(uuid4()), str(uuid4())
    j_src, j_side = str(uuid4()), str(uuid4())
    h_src, h_side = str(uuid4()), str(uuid4())
    shard_jobs: list[tuple[str, str]] = []

    async def write_ver_and_attempts(conn):
        await conn.execute(
            "INSERT INTO case_versions (version_id,workflow_id,definition_json,created_ts) VALUES (?,?,?,?)",
            (version_id, wid, graph.model_dump_json(), now),
        )
        await conn.execute(
            "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,batch_id,"
            "case_revision,values_json,state,created_ts,mode,target_node_id,snapshot_published) "
            "VALUES (?,?,?,?,?,?,'{}','done',?,'full','src',1)",
            (a_src, wid, case_id, version_id, str(uuid4()), revision, now),
        )
        await conn.execute(
            "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,batch_id,"
            "case_revision,values_json,state,created_ts,mode,target_node_id,snapshot_published) "
            "VALUES (?,?,?,?,?,?,'{}','done',?,'full','side',1)",
            (a_side, wid, case_id, version_id, str(uuid4()), revision, now + 1),
        )

    await db.write(write_ver_and_attempts)

    snap_src = await store.create_snapshot(
        workflow_id=wid, graph=graph, case_attempt=(a_src, case_id)
    )

    async def write_src_job(conn):
        await conn.execute(
            "INSERT INTO jobs (job_id,node_id,algorithm_name,algorithm_version,params_json,"
            "input_handles_json,state,created_ts,updated_ts,workflow_id,snapshot_id,graph_node_id,expected_shards) "
            "VALUES (?,'node-1','demo/src',?,'{}','{}','done',?,?,?,?,?,?)",
            (
                j_src,
                src_alg_version,
                now,
                now + 0.5,
                wid,
                snap_src.snapshot_id,
                "src",
                2 if fanout else None,
            ),
        )
        await conn.execute(
            "INSERT INTO snapshot_jobs (snapshot_id,job_id,graph_node_id) VALUES (?,?,?)",
            (snap_src.snapshot_id, j_src, "src"),
        )
        await conn.execute(
            "INSERT INTO handles (handle_id,node_id,job_id,kind,tags_json,path,size_bytes,created_ts,output_port_name) "
            "VALUES (?,'node-1',?,'dir','[\"x\"]',?,100,?,'out')",
            (h_src, j_src, f"/tmp/w/{wid}/j/{j_src}/out", now + 0.5),
        )
        if record_code_identity:
            await conn.execute(
                "INSERT INTO job_code_identities (job_id,record_json) VALUES (?,?)",
                (j_src, json.dumps({"sha256": src_sha})),
            )
        if fanout:
            for idx in range(2):
                sjid = str(uuid4())
                shid = str(uuid4())
                shard_jobs.append((sjid, shid))
                await conn.execute(
                    "INSERT INTO jobs (job_id,node_id,algorithm_name,algorithm_version,params_json,"
                    "input_handles_json,state,created_ts,updated_ts,workflow_id,snapshot_id,graph_node_id,parent_job_id,shard_element_id) "
                    "VALUES (?,'node-1','demo/src',?,'{}','{}','done',?,?,?,?,?,?,?)",
                    (
                        sjid,
                        src_alg_version,
                        now,
                        now + 0.4,
                        wid,
                        snap_src.snapshot_id,
                        "src",
                        j_src,
                        f"cam{idx}",
                    ),
                )
                await conn.execute(
                    "INSERT INTO snapshot_jobs (snapshot_id,job_id,graph_node_id) VALUES (?,?,?)",
                    (snap_src.snapshot_id, sjid, "src"),
                )
                await conn.execute(
                    "INSERT INTO handles (handle_id,node_id,job_id,kind,tags_json,path,size_bytes,created_ts,output_port_name) "
                    "VALUES (?,'node-1',?,'dir','[\"x\"]',?,50,?,'out')",
                    (shid, sjid, f"/tmp/w/{wid}/j/{j_src}/out/cam{idx}", now + 0.4),
                )

    await db.write(write_src_job)

    witness_src = digest(
        [
            "manual",
            wid,
            case_id,
            version_id,
            revision,
            snap_src.snapshot_id,
            "src",
            j_src,
            snap_src.snapshot_id,
        ]
    )
    snap_side = await store.create_snapshot(
        workflow_id=wid,
        graph=graph,
        case_attempt=(a_side, case_id),
        parent_snapshot_id=snap_src.snapshot_id,
        inherited_members=[(j_src, "src")],
        case_inheritance=[
            (
                "src",
                j_src,
                snap_src.snapshot_id,
                version_id,
                snap_src.snapshot_id,
                version_id,
                witness_src,
            )
        ],
    )

    async def write_side_job(conn):
        await conn.execute(
            "INSERT INTO jobs (job_id,node_id,algorithm_name,algorithm_version,params_json,"
            "input_handles_json,state,created_ts,updated_ts,workflow_id,snapshot_id,graph_node_id) "
            "VALUES (?,'node-1','demo/side','0.1.0','{}',?,'done',?,?,?,?,?)",
            (
                j_side,
                json.dumps({"inp": h_src}),
                now + 1,
                now + 1.5,
                wid,
                snap_side.snapshot_id,
                "side",
            ),
        )
        await conn.execute(
            "INSERT INTO snapshot_jobs (snapshot_id,job_id,graph_node_id) VALUES (?,?,?)",
            (snap_side.snapshot_id, j_side, "side"),
        )
        await conn.execute(
            "INSERT INTO handles (handle_id,node_id,job_id,kind,tags_json,path,size_bytes,created_ts,output_port_name) "
            "VALUES (?,'node-1',?,'dir','[\"x\"]',?,100,?,'out')",
            (h_side, j_side, f"/tmp/w/{wid}/j/{j_side}/out", now + 1.5),
        )
        await conn.execute(
            "INSERT INTO job_code_identities (job_id,record_json) VALUES (?,?)",
            (j_side, json.dumps({"sha256": SIDE_SHA})),
        )

    await db.write(write_side_job)
    return {
        "wid": wid,
        "case_id": case_id,
        "version_id": version_id,
        "revision": revision,
        "snap_src": snap_src.snapshot_id,
        "snap_side": snap_side.snapshot_id,
        "a_src": a_src,
        "a_side": a_side,
        "j_src": j_src,
        "j_side": j_side,
        "h_src": h_src,
        "h_side": h_side,
        "shard_jobs": shard_jobs,
    }


async def _add_dst_attempt(db, wid: str, case_id: str, version_id: str, revision: str) -> str:
    aid = str(uuid4())
    now = time.time() + 10

    async def write(conn):
        await conn.execute(
            "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,batch_id,"
            "case_revision,values_json,state,created_ts,mode,target_node_id,snapshot_published) "
            "VALUES (?,?,?,?,?,?,'{}','running',?,'full','dst',0)",
            (aid, wid, case_id, version_id, str(uuid4()), revision, now),
        )

    await db.write(write)
    return aid


def test_deleted_origin_snapshot_keeps_inherited_single_and_fanout_jobs_usable(
    tmp_path, monkeypatch
):
    """Deleting a superseded origin snapshot must keep shared single and fan-out jobs usable."""
    graph = _make_graph()

    async def scenario(fanout: bool):
        db = await open_database(tmp_path / f"lineage-{fanout}.sqlite")
        try:
            store = WorkflowStore(db)
            app = SimpleNamespace(
                state=SimpleNamespace(
                    db=db,
                    workflows=store,
                    registry=_DummyRegistry(),
                    hub=_DummyHub(),
                )
            )
            seeded = await _seed_case_chain(db, store, graph, fanout=fanout)

            # Real snapshot_delete removes origin snapshot while preserving shared job family.
            deleted_result = await snapshot_delete.delete_snapshot(app, seeded["snap_src"])
            assert deleted_result["state"] == "deleted"
            assert deleted_result["jobs_removed"] == 0
            assert deleted_result["jobs_kept_shared"] == (3 if fanout else 1)

            # Confirm origin attempt's snapshot_id was set to NULL by ON DELETE SET NULL.
            async with db.read() as conn:
                (orig_sid,) = await (
                    await conn.execute(
                        "SELECT snapshot_id FROM case_attempts WHERE attempt_id=?",
                        (seeded["a_src"],),
                    )
                ).fetchone()
                assert orig_sid is None

            captured: list[dict] = []
            _patch_case_node_exec(monkeypatch, graph, captured)
            a_dst = await _add_dst_attempt(
                db, seeded["wid"], seeded["case_id"], seeded["version_id"], seeded["revision"]
            )
            published_sids: list[str] = []

            async def published(sid):
                published_sids.append(sid)

            await case_node_run.run_case_node(
                app,
                seeded["wid"],
                a_dst,
                seeded["case_id"],
                graph,
                {},
                "dst",
                published,
            )
            assert len(captured) == 1
            assert captured[0]["seed_outputs"] == {"src": {"out": seeded["h_src"]}}
            assert len(published_sids) == 1

            # Under Cases Continue semantics, continuing an unrun downstream node
            # on the exact same unchanged version & Case appends to snap_side.
            new_sid = published_sids[0]
            assert new_sid == seeded["snap_side"]
            async with db.read() as conn:
                proof_row = await (
                    await conn.execute(
                        "SELECT source_snapshot_id, source_version_id, origin_snapshot_id, origin_version_id, witness_sha256 "
                        "FROM case_inherited_nodes WHERE snapshot_id=? AND graph_node_id='src'",
                        (new_sid,),
                    )
                ).fetchone()
                assert proof_row is not None
                assert proof_row[0] == seeded["snap_src"]
                assert proof_row[1] == seeded["version_id"]
                assert proof_row[2] == seeded["snap_src"]
                assert proof_row[3] == seeded["version_id"]
                assert len(proof_row[4]) == 64

            # Record a completed dst job on snap_side and mark a_dst done so
            # rerunning dst produces a legitimate Fork snapshot (fork_sid != snap_side).
            await db.write(
                lambda conn: conn.execute(
                    "UPDATE case_attempts SET state='done' WHERE attempt_id=?", (a_dst,)
                )
            )
            dst_job_id = str(uuid4())
            await db.write(
                lambda conn: conn.execute(
                    "INSERT INTO jobs (job_id, snapshot_id, workflow_id, node_id, graph_node_id, "
                    "algorithm_name, algorithm_version, params_json, input_handles_json, state, created_ts, updated_ts) "
                    "VALUES (?, ?, ?, 'node-1', 'dst', 'test/dst', '1.0.0', '{}', '{}', 'done', 3.0, 3.0)",
                    (dst_job_id, seeded["snap_side"], seeded["wid"]),
                )
            )
            await db.write(
                lambda conn: conn.execute(
                    "INSERT INTO snapshot_jobs (snapshot_id, job_id, graph_node_id) VALUES (?, ?, 'dst')",
                    (seeded["snap_side"], dst_job_id),
                )
            )

            a_fork = await _add_dst_attempt(
                db, seeded["wid"], seeded["case_id"], seeded["version_id"], seeded["revision"]
            )
            published_sids.clear()
            captured.clear()
            await case_node_run.run_case_node(
                app,
                seeded["wid"],
                a_fork,
                seeded["case_id"],
                graph,
                {},
                "dst",
                published,
            )
            assert len(captured) == 1
            assert captured[0]["seed_outputs"] == {"src": {"out": seeded["h_src"]}}
            fork_sid = published_sids[0]
            assert fork_sid != seeded["snap_side"]
            async with db.read() as conn:
                proof_row = await (
                    await conn.execute(
                        "SELECT source_snapshot_id, source_version_id, origin_snapshot_id, origin_version_id, witness_sha256 "
                        "FROM case_inherited_nodes WHERE snapshot_id=? AND graph_node_id='src'",
                        (fork_sid,),
                    )
                ).fetchone()
                assert proof_row is not None
                assert proof_row[0] == seeded["snap_side"]
                assert proof_row[1] == seeded["version_id"]
                assert proof_row[2] == seeded["snap_src"]
                assert proof_row[3] == seeded["version_id"]
                assert len(proof_row[4]) == 64

            # Multi-hop: delete the intermediate snapshot (snap_side) too; fork_sid must still work!
            # First mark snap_side's exclusive side job delete without hitting a real node.
            async def fake_delete_artifact(app_, session, handle, excluding_snapshot=None):
                return {"freed_bytes": 0, "already_missing": False}

            monkeypatch.setattr(snapshot_delete.art, "delete_artifact", fake_delete_artifact)
            await snapshot_delete.delete_snapshot(app, seeded["snap_side"])

            # Mark the fork dst attempt terminal before starting the second hop.
            await db.write(
                lambda conn: conn.execute(
                    "UPDATE case_attempts SET state='done' WHERE attempt_id=?", (a_fork,)
                )
            )
            a_dst2 = await _add_dst_attempt(
                db, seeded["wid"], seeded["case_id"], seeded["version_id"], seeded["revision"]
            )
            captured.clear()
            await case_node_run.run_case_node(
                app,
                seeded["wid"],
                a_dst2,
                seeded["case_id"],
                graph,
                {},
                "dst",
                published,
            )
            assert len(captured) == 1
            assert captured[0]["seed_outputs"] == {"src": {"out": seeded["h_src"]}}
        finally:
            await db.close()

    asyncio.run(scenario(fanout=False))
    asyncio.run(scenario(fanout=True))


def test_deleted_origin_fanout_with_deleted_shard_or_failed_shard_is_rejected(
    tmp_path, monkeypatch
):
    graph = _make_graph()

    async def scenario(corrupt_kind: str):
        db = await open_database(tmp_path / f"fanout-{corrupt_kind}.sqlite")
        try:
            store = WorkflowStore(db)
            app = SimpleNamespace(
                state=SimpleNamespace(
                    db=db,
                    workflows=store,
                    registry=_DummyRegistry(),
                    hub=_DummyHub(),
                )
            )
            seeded = await _seed_case_chain(db, store, graph, fanout=True)
            await snapshot_delete.delete_snapshot(app, seeded["snap_src"])

            shard_job_id, shard_handle_id = seeded["shard_jobs"][0]

            async def corrupt(conn):
                if corrupt_kind == "deleted_shard_handle":
                    await conn.execute(
                        "UPDATE handles SET deleted_ts=? WHERE handle_id=?",
                        (time.time(), shard_handle_id),
                    )
                else:
                    await conn.execute(
                        "UPDATE jobs SET state='failed' WHERE job_id=?",
                        (shard_job_id,),
                    )

            await db.write(corrupt)
            captured: list[dict] = []
            _patch_case_node_exec(monkeypatch, graph, captured)
            a_dst = await _add_dst_attempt(
                db, seeded["wid"], seeded["case_id"], seeded["version_id"], seeded["revision"]
            )
            with pytest.raises(ValueError, match="上游节点 src 的 out 没有可用结果"):
                await case_node_run.run_case_node(
                    app,
                    seeded["wid"],
                    a_dst,
                    seeded["case_id"],
                    graph,
                    {},
                    "dst",
                    lambda _: asyncio.sleep(0),
                )
            assert captured == []
        finally:
            await db.close()

    asyncio.run(scenario("deleted_shard_handle"))
    asyncio.run(scenario("failed_shard"))


@pytest.mark.parametrize(
    "tamper_kind",
    [
        "missing_proof",
        "bad_witness_sha",
        "wrong_origin_snapshot_in_proof",
        "nonexistent_origin_version",
        "cross_case_proof_copied",
        "cross_version_manual_without_job_witness",
        "mismatched_code_identity",
        "missing_code_identity",
        "mismatched_algorithm_version",
        "surviving_legacy_origin_snapshot",
        "full_parent_forged_proof",
    ],
)
def test_deleted_origin_rejects_missing_corrupted_cross_case_or_mismatched_identity(
    tmp_path, monkeypatch, tamper_kind
):
    graph = _make_graph()

    async def scenario():
        db = await open_database(tmp_path / f"tamper-{tamper_kind}.sqlite")
        try:
            store = WorkflowStore(db)
            app = SimpleNamespace(
                state=SimpleNamespace(
                    db=db,
                    workflows=store,
                    registry=_DummyRegistry(),
                    hub=_DummyHub(),
                )
            )
            seeded = await _seed_case_chain(
                db,
                store,
                graph,
                record_code_identity=(tamper_kind != "missing_code_identity"),
                src_sha=("f" * 64 if tamper_kind == "mismatched_code_identity" else SRC_SHA),
                src_alg_version=(
                    "0.2.0" if tamper_kind == "mismatched_algorithm_version" else "0.1.0"
                ),
            )

            if tamper_kind != "surviving_legacy_origin_snapshot":
                await snapshot_delete.delete_snapshot(app, seeded["snap_src"])

            async def mutate(conn):
                if tamper_kind == "missing_proof":
                    await conn.execute(
                        "DELETE FROM case_inherited_nodes WHERE snapshot_id=? AND graph_node_id='src'",
                        (seeded["snap_side"],),
                    )
                elif tamper_kind == "bad_witness_sha":
                    await conn.execute(
                        "UPDATE case_inherited_nodes SET witness_sha256=? WHERE snapshot_id=? AND graph_node_id='src'",
                        ("0" * 64, seeded["snap_side"]),
                    )
                elif tamper_kind == "wrong_origin_snapshot_in_proof":
                    await conn.execute(
                        "UPDATE case_inherited_nodes SET origin_snapshot_id='other-snap' WHERE snapshot_id=? AND graph_node_id='src'",
                        (seeded["snap_side"],),
                    )
                elif tamper_kind == "nonexistent_origin_version":
                    await conn.execute(
                        "UPDATE case_inherited_nodes SET origin_version_id='ghost-version' WHERE snapshot_id=? AND graph_node_id='src'",
                        (seeded["snap_side"],),
                    )
                elif tamper_kind == "cross_case_proof_copied":
                    forged = digest(
                        [
                            "manual",
                            seeded["wid"],
                            "other-case",
                            seeded["version_id"],
                            seeded["revision"],
                            seeded["snap_src"],
                            "src",
                            seeded["j_src"],
                            seeded["snap_src"],
                        ]
                    )
                    await conn.execute(
                        "UPDATE case_inherited_nodes SET witness_sha256=? WHERE snapshot_id=? AND graph_node_id='src'",
                        (forged, seeded["snap_side"]),
                    )
                elif tamper_kind == "cross_version_manual_without_job_witness":
                    await conn.execute(
                        "INSERT INTO case_versions (version_id,workflow_id,definition_json,created_ts) VALUES ('old-ver',?,?,?)",
                        (seeded["wid"], graph.model_dump_json(), time.time() - 10),
                    )
                    await conn.execute(
                        "UPDATE case_inherited_nodes SET origin_version_id='old-ver' WHERE snapshot_id=? AND graph_node_id='src'",
                        (seeded["snap_side"],),
                    )
                elif tamper_kind == "surviving_legacy_origin_snapshot":
                    # Turn snap_src into a surviving legacy unscoped snapshot (case_id=NULL, no case_attempt).
                    await conn.execute(
                        "DELETE FROM case_attempts WHERE attempt_id=?", (seeded["a_src"],)
                    )
                    await conn.execute(
                        "UPDATE snapshots SET case_id=NULL WHERE snapshot_id=?",
                        (seeded["snap_src"],),
                    )
                elif tamper_kind == "full_parent_forged_proof":
                    await conn.execute(
                        "UPDATE case_attempts SET mode='full', target_node_id=NULL WHERE attempt_id=?",
                        (seeded["a_side"],),
                    )

            await db.write(mutate)
            captured: list[dict] = []
            _patch_case_node_exec(monkeypatch, graph, captured)
            a_dst = await _add_dst_attempt(
                db, seeded["wid"], seeded["case_id"], seeded["version_id"], seeded["revision"]
            )
            with pytest.raises(ValueError, match="上游节点 src 的 out 没有可用结果"):
                await case_node_run.run_case_node(
                    app,
                    seeded["wid"],
                    a_dst,
                    seeded["case_id"],
                    graph,
                    {},
                    "dst",
                    lambda _: asyncio.sleep(0),
                )
            assert captured == []
        finally:
            await db.close()

    asyncio.run(scenario())


def test_case_reuse_inherit_works_after_origin_deleted_and_rejects_forged(tmp_path):
    """CaseReuse._inherit allows valid deleted-origin proofs and rejects corrupted/foreign ones."""
    graph = _make_graph()

    async def scenario():
        db = await open_database(tmp_path / "reuse.sqlite")
        try:
            store = WorkflowStore(db)
            app = SimpleNamespace(
                state=SimpleNamespace(
                    db=db,
                    workflows=store,
                    registry=_DummyRegistry(),
                    hub=_DummyHub(),
                )
            )
            seeded = await _seed_case_chain(db, store, graph)
            await snapshot_delete.delete_snapshot(app, seeded["snap_src"])

            # Create a new incremental target snapshot in the same Case.
            a_inc = str(uuid4())
            now = time.time() + 20

            async def write_inc(conn):
                await conn.execute(
                    "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,batch_id,"
                    "case_revision,values_json,state,created_ts,mode,target_node_id,snapshot_published) "
                    "VALUES (?,?,?,?,?,?,'{}','running',?,'incremental',NULL,1)",
                    (
                        a_inc,
                        seeded["wid"],
                        seeded["case_id"],
                        seeded["version_id"],
                        str(uuid4()),
                        "0",
                        now,
                    ),
                )

            await db.write(write_inc)
            snap_inc = await store.create_snapshot(
                workflow_id=seeded["wid"], graph=graph, case_attempt=(a_inc, seeded["case_id"])
            )
            evidence = {
                "runtime": "r" * 64,
                "node": "n" * 64,
                "inputs": {},
                "outputs": {
                    "out": [
                        seeded["h_src"],
                        seeded["j_src"],
                        "node-1",
                        f"/tmp/w/{seeded['wid']}/j/{seeded['j_src']}/out",
                        0,
                    ]
                },
                "identities": {},
            }
            reuse = CaseReuse(app, snap_inc, (seeded["snap_side"], seeded["version_id"]), {})
            ok = await reuse._inherit(graph.nodes[0], {"job_id": seeded["j_src"]}, evidence)
            assert ok is True

            # Verify stored witness on job allows a second incremental hop even after snap_side is gone.
            async def store_witness(conn):
                await conn.execute(
                    "UPDATE case_attempts SET state='done' WHERE attempt_id=?", (a_inc,)
                )
                await conn.execute(
                    "INSERT INTO case_job_witnesses (job_id, witness_json) VALUES (?,?)",
                    (seeded["j_src"], json.dumps(evidence)),
                )

            await db.write(store_witness)

            a_inc2 = str(uuid4())

            async def write_inc2(conn):
                await conn.execute(
                    "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,batch_id,"
                    "case_revision,values_json,state,created_ts,mode,target_node_id,snapshot_published) "
                    "VALUES (?,?,?,?,?,?,'{}','running',?,'incremental',NULL,1)",
                    (
                        a_inc2,
                        seeded["wid"],
                        seeded["case_id"],
                        seeded["version_id"],
                        str(uuid4()),
                        "0",
                        now + 1,
                    ),
                )

            await db.write(write_inc2)
            snap_inc2 = await store.create_snapshot(
                workflow_id=seeded["wid"], graph=graph, case_attempt=(a_inc2, seeded["case_id"])
            )
            reuse2 = CaseReuse(app, snap_inc2, (snap_inc.snapshot_id, seeded["version_id"]), {})
            assert (
                await reuse2._inherit(graph.nodes[0], {"job_id": seeded["j_src"]}, evidence) is True
            )

            # Cross-Case incremental attempt MUST be rejected.
            a_other = str(uuid4())

            async def write_other(conn):
                await conn.execute(
                    "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,batch_id,"
                    "case_revision,values_json,state,created_ts,mode,target_node_id,snapshot_published) "
                    "VALUES (?,?,?,?,?,?,'{}','running',?,'incremental',NULL,1)",
                    (
                        a_other,
                        seeded["wid"],
                        "other-case",
                        seeded["version_id"],
                        str(uuid4()),
                        "0",
                        now + 2,
                    ),
                )

            await db.write(write_other)
            snap_other = await store.create_snapshot(
                workflow_id=seeded["wid"], graph=graph, case_attempt=(a_other, "other-case")
            )
            reuse_other = CaseReuse(
                app, snap_other, (snap_inc.snapshot_id, seeded["version_id"]), {}
            )
            assert (
                await reuse_other._inherit(graph.nodes[0], {"job_id": seeded["j_src"]}, evidence)
                is False
            )

            # Tampered witness_sha256 on snap_inc MUST be rejected on next hop.
            async def tamper(conn):
                await conn.execute(
                    "UPDATE case_inherited_nodes SET witness_sha256=? WHERE snapshot_id=? AND graph_node_id='src'",
                    ("1" * 64, snap_inc.snapshot_id),
                )

            await db.write(tamper)
            a_inc3 = str(uuid4())

            async def write_inc3(conn):
                await conn.execute(
                    "UPDATE case_attempts SET state='done' WHERE attempt_id=?", (a_inc2,)
                )
                await conn.execute(
                    "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,batch_id,"
                    "case_revision,values_json,state,created_ts,mode,target_node_id,snapshot_published) "
                    "VALUES (?,?,?,?,?,?,'{}','running',?,'incremental',NULL,1)",
                    (
                        a_inc3,
                        seeded["wid"],
                        seeded["case_id"],
                        seeded["version_id"],
                        str(uuid4()),
                        "0",
                        now + 3,
                    ),
                )

            await db.write(write_inc3)
            snap_inc3 = await store.create_snapshot(
                workflow_id=seeded["wid"], graph=graph, case_attempt=(a_inc3, seeded["case_id"])
            )
            reuse3 = CaseReuse(app, snap_inc3, (snap_inc.snapshot_id, seeded["version_id"]), {})
            assert (
                await reuse3._inherit(graph.nodes[0], {"job_id": seeded["j_src"]}, evidence)
                is False
            )
        finally:
            await db.close()

    asyncio.run(scenario())


def test_alive_origin_happy_path_still_works(tmp_path, monkeypatch):
    """Happy path with surviving origin snapshot remains intact."""
    graph = _make_graph()

    async def scenario():
        db = await open_database(tmp_path / "alive.sqlite")
        try:
            store = WorkflowStore(db)
            app = SimpleNamespace(
                state=SimpleNamespace(
                    db=db,
                    workflows=store,
                    registry=_DummyRegistry(),
                    hub=_DummyHub(),
                )
            )
            seeded = await _seed_case_chain(db, store, graph)
            captured: list[dict] = []
            _patch_case_node_exec(monkeypatch, graph, captured)
            a_dst = await _add_dst_attempt(
                db, seeded["wid"], seeded["case_id"], seeded["version_id"], seeded["revision"]
            )
            await case_node_run.run_case_node(
                app,
                seeded["wid"],
                a_dst,
                seeded["case_id"],
                graph,
                {},
                "dst",
                lambda _: asyncio.sleep(0),
            )
            assert len(captured) == 1
            assert captured[0]["seed_outputs"] == {"src": {"out": seeded["h_src"]}}
        finally:
            await db.close()

    asyncio.run(scenario())


def test_isolated_http_api_single_node_run_succeeds_after_origin_snapshot_deleted(
    tmp_path, monkeypatch
):
    """End-to-end isolated FastAPI HTTP test: DELETE origin snapshot, then POST node run."""
    from fastapi.testclient import TestClient

    from hololab.gateway import cases, device_bindings
    from hololab.gateway.app import create_app

    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    monkeypatch.setenv("HOLOLAB_HOME", str(tmp_path / "home"))
    db_path = tmp_path / "api-lineage.sqlite"
    graph = _make_graph()

    default_rev = digest({})

    async def seed():
        db = await open_database(db_path)
        try:
            store = WorkflowStore(db)
            return await _seed_case_chain(
                db, store, graph, version_id="ver-api-1", revision=default_rev
            )
        finally:
            await db.close()

    seeded = asyncio.run(seed())
    captured: list[dict] = []

    async def fake_route(app, g, *, required=None, **kwargs):
        for n in g.nodes:
            if n.kind == "algorithm":
                n.assigned_node_id = "node-1"
        return {"revision": 0}

    async def fake_capture(app, g, *, required=None):
        shas = {"src": SRC_SHA, "side": SIDE_SHA, "dst": DST_SHA}
        for n in g.nodes:
            if n.id in shas:
                n.code_identity = {"sha256": shas[n.id]}

    monkeypatch.setattr(device_bindings, "resolve_devices", fake_route)
    monkeypatch.setattr(cases, "capture_code_identities", fake_capture)
    _patch_case_node_exec(monkeypatch, graph, captured)

    app = create_app(db_path=db_path)
    with TestClient(app) as client:
        app.state.gateway_started_ts = 0
        # Delete the origin snapshot through the real HTTP endpoint.
        del_resp = client.delete(f"/api/snapshots/{seeded['snap_src']}")
        assert del_resp.status_code == 200, del_resp.text
        assert del_resp.json()["state"] == "deleted"
        assert del_resp.json()["jobs_kept_shared"] == 1

        # Trigger downstream single-node run on the exact version via real HTTP endpoint.
        batch_id = str(uuid4())
        run_resp = client.post(
            f"/api/workflows/{seeded['wid']}/cases/{seeded['case_id']}/nodes/dst/run",
            json={
                "batch_id": batch_id,
                "case_revision": seeded["revision"],
                "version_id": seeded["version_id"],
            },
        )
        assert run_resp.status_code == 202, run_resp.text

        deadline = time.monotonic() + 5
        attempt = None
        while time.monotonic() < deadline:
            poll = client.get(f"/api/workflows/{seeded['wid']}/cases/batches/{batch_id}")
            poll.raise_for_status()
            attempt = poll.json()["attempts"][0]
            if attempt["state"] in {"done", "failed", "cancelled"}:
                break
            time.sleep(0.05)

        assert attempt is not None
        assert attempt["state"] == "done", attempt
        assert attempt["error"] is None
        assert attempt["snapshot_id"] is not None
        assert len(captured) == 1
        assert captured[0]["seed_outputs"] == {"src": {"out": seeded["h_src"]}}

        snap_resp = client.get(f"/api/snapshots/{attempt['snapshot_id']}")
        snap_resp.raise_for_status()
        inherited = snap_resp.json()["case_evidence"]["inherited_nodes"]
        by_node = {item["graph_node_id"]: item for item in inherited}
        assert by_node["src"]["job_id"] == seeded["j_src"]
        assert by_node["src"]["origin_snapshot_id"] == seeded["snap_src"]
        assert by_node["src"]["origin_version_id"] == seeded["version_id"]
