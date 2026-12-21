"""Evidence-gated reuse for a single Case attempt."""

from __future__ import annotations

import json
import uuid

from fastapi import HTTPException

from hololab.gateway.artifact_lifecycle import (
    validate_input_references,
    validate_job_references,
    validate_snapshot_writable,
)
from hololab.gateway.case_lineage import (
    InheritanceProof,
    OriginAttempt,
    resolve_member_origin_version,
)
from hololab.gateway.preparation import digest, semantic_node
from hololab.package_identity import offered_identity, package_key
from hololab.protocol.messages import CaseDataIdentityReq, CodeIdentityReq


def opted_in(record):
    # This field is read from the content-hashed raw manifest. The caller,
    # recipe and draft payload cannot confer permission to reuse a result.
    manifest = record.get("manifest", {}).get("normalized", {})
    return (
        manifest.get("case_reuse") is True
        and not manifest.get("cold")
        and not record.get("uncovered")
    )


def runtime_key(record):
    environment = record.get("environment", {})
    if (
        environment.get("status") != "satisfied"
        or not environment.get("environment_fingerprint")
        or "system-path" in environment.get("package_sources", {}).values()
    ):
        return None
    return digest(
        {
            "code": [record.get(k) for k in ("format", "sha256", "controls")],
            "environment": {
                key: environment.get(key)
                for key in (
                    "prefix",
                    "environment_fingerprint",
                    "python",
                    "packages",
                    "package_sources",
                    "hardware",
                    "requires",
                    "runtime",
                )
            },
        }
    )


async def incremental_parent(app, attempt_id):
    """One lineage head per Case. Ignore manual preflight failures with no run."""
    async with (
        app.state.db.read() as conn,
        conn.execute(
            """
            SELECT prior.snapshot_id, prior.version_id, prior.state, prior.mode
            FROM case_attempts current JOIN case_attempts prior
             ON prior.workflow_id=current.workflow_id AND prior.case_id=current.case_id
            WHERE current.attempt_id=? AND prior.rowid<current.rowid
              AND (prior.target_node_id IS NULL OR prior.snapshot_published=1)
            ORDER BY prior.rowid DESC LIMIT 1
            """,
            (attempt_id,),
        ) as cursor,
    ):
        prior = await cursor.fetchone()
    # Never search past a newer failed or deleted run for an older success.
    # Auto-synced shared-canvas snapshots (mode='sync', state='pending') carry
    # forward verified prior outputs and remain valid incremental parents.
    return (
        prior[:2]
        if prior
        and prior[0]
        and (prior[2] == "done" or (prior[2] == "pending" and prior[3] == "sync"))
        else None
    )


class CaseReuse:
    def __init__(self, app, snapshot, source, candidates):
        self.app = app
        self.snapshot = snapshot
        self.source = source
        self.candidates = candidates

    @classmethod
    async def for_attempt(cls, app, snapshot, source):
        candidates = {}
        if source:
            jobs = await app.state.jobs_store.list_by_snapshot(source[0])
            candidates = {
                job["graph_node_id"]: job
                for job in jobs
                if job["state"] == "done"
                and not job["parent_job_id"]
                and not job["reused_from_job_id"]
            }
        return cls(app, snapshot, source, candidates)

    async def _addresses(self, session, handles):
        result = {}
        for port, hid in handles.items():
            handle = await self.app.state.handles.get(hid)
            if handle is None or handle.deleted_ts is not None or handle.node_id != session.node_id:
                # Remote transfer/cache contents need their own attestation.
                return None
            result[port] = [
                hid,
                handle.job_id,
                handle.node_id,
                handle.path,
                handle.location_version,
            ]
        return result

    async def _observe(self, node, pack, inputs, outputs):
        from hololab.gateway.app import _await_node_reply

        expected = node.code_identity or {}
        session = self.app.state.registry.get_session(node.assigned_node_id)
        if session is None or not session.case_data_identity or not opted_in(expected):
            return None
        ins = await self._addresses(session, inputs)
        outs = await self._addresses(session, outputs)
        if ins is None or outs is None:
            return None
        paths = {entry[3] for entry in (*ins.values(), *outs.values())}
        for key, spec in pack.get("params", {}).items():
            value = node.params.get(key)
            if value is None:
                continue
            if spec["type"] == "path":
                paths.add(value)
            elif spec["type"] == "array" and spec.get("items") == "path":
                paths.update(value)
        if len(paths) > 64 or any(not path or not isinstance(path, str) for path in paths):
            return None
        try:
            name, version = offered_identity(
                session.packs, node.algorithm_name, node.algorithm_version
            )
            req_id = str(uuid.uuid4())
            reply = await _await_node_reply(
                self.app,
                session,
                "code_identity_req",
                CodeIdentityReq(req_id=req_id, algorithm_name=name, algorithm_version=version),
                req_id,
                pending_key="pending_code_identities",
                timeout_s=20,
            )
            record = reply.get("record") or {}
            environment = runtime_key(record)
            if (
                not environment
                or record.get("sha256") != expected.get("sha256")
                or not opted_in(record)
            ):
                return None
            req_id = str(uuid.uuid4())
            reply = await _await_node_reply(
                self.app,
                session,
                "case_data_identity_req",
                CaseDataIdentityReq(req_id=req_id, paths=sorted(paths)),
                req_id,
                pending_key="pending_case_data_identities",
                timeout_s=15,
            )
        except (HTTPException, ValueError):
            return None
        identities = reply.get("identities")
        if identities is None or identities.keys() != paths:
            return None
        if self.app.state.registry.get_session(node.assigned_node_id) is not session:
            return None
        return {
            "runtime": environment,
            "node": digest(semantic_node(node)),
            "inputs": ins,
            "outputs": outs,
            "identities": identities,
        }

    async def _inherit(self, node, job, evidence):
        assert self.source is not None
        source_id, source_version = self.source
        jid = job["job_id"]
        sid = self.snapshot.snapshot_id

        async def record(conn):
            async with conn.execute(
                """
                SELECT j.workflow_id, j.graph_node_id, j.snapshot_id, j.state,
                       j.reused_from_job_id, j.algorithm_name, j.algorithm_version,
                       parent.version_id, parent.case_revision, parent.mode, parent.target_node_id,
                       origin.workflow_id, origin.case_id, origin.version_id, origin.case_revision,
                       EXISTS (SELECT 1 FROM snapshots os WHERE os.snapshot_id=j.snapshot_id),
                       inherited.source_snapshot_id, inherited.source_version_id,
                       inherited.origin_snapshot_id, inherited.origin_version_id,
                       inherited.witness_sha256,
                       EXISTS (SELECT 1 FROM case_versions cv
                               WHERE cv.version_id=inherited.origin_version_id
                                 AND cv.workflow_id=s.workflow_id),
                       EXISTS (SELECT 1 FROM case_versions cv
                               WHERE cv.version_id=inherited.source_version_id
                                 AND cv.workflow_id=s.workflow_id),
                       witness.witness_json,
                       jci.record_json,
                       EXISTS (SELECT 1 FROM handles h
                               WHERE (h.job_id=j.job_id
                                      OR h.job_id IN (SELECT child.job_id FROM jobs child
                                                      WHERE child.parent_job_id=j.job_id))
                                 AND h.deleted_ts IS NOT NULL),
                       EXISTS (SELECT 1 FROM jobs child
                               WHERE child.parent_job_id=j.job_id AND child.state!='done')
                FROM snapshot_jobs sj JOIN snapshots s USING (snapshot_id)
                JOIN case_attempts parent ON parent.attempt_id = (
                  SELECT pa.attempt_id FROM case_attempts pa
                  WHERE pa.snapshot_id = s.snapshot_id
                    AND pa.workflow_id = s.workflow_id
                    AND pa.case_id = s.case_id
                  ORDER BY pa.created_ts DESC, pa.rowid DESC
                  LIMIT 1
                )
                JOIN jobs j USING (job_id)
                LEFT JOIN case_inherited_nodes inherited ON inherited.snapshot_id=sj.snapshot_id
                  AND inherited.graph_node_id=sj.graph_node_id AND inherited.job_id=j.job_id
                LEFT JOIN case_attempts origin ON origin.attempt_id = (
                  SELECT oa.attempt_id FROM case_attempts oa
                  WHERE oa.snapshot_id = j.snapshot_id
                  ORDER BY oa.created_ts DESC, oa.rowid DESC
                  LIMIT 1
                )
                LEFT JOIN case_job_witnesses witness ON witness.job_id=j.job_id
                LEFT JOIN job_code_identities jci ON jci.job_id=j.job_id
                WHERE sj.snapshot_id=? AND sj.job_id=? AND sj.graph_node_id=?
                  AND s.workflow_id=? AND s.case_id=?
                  AND parent.version_id=?
                  AND j.parent_job_id IS NULL
                """,
                (
                    source_id,
                    jid,
                    node.id,
                    self.snapshot.workflow_id,
                    self.snapshot.case_id,
                    source_version,
                ),
            ) as cursor:
                row = await cursor.fetchone()
            if not row:
                return False
            (
                job_workflow_id,
                job_graph_node_id,
                job_snapshot_id,
                job_state,
                job_reused_from_job_id,
                job_algorithm_name,
                job_algorithm_version,
                parent_version_id,
                parent_case_revision,
                parent_mode,
                parent_target_node_id,
                origin_workflow_id,
                origin_case_id,
                origin_version_id,
                origin_case_revision,
                origin_snapshot_exists,
                proof_source_snapshot_id,
                proof_source_version_id,
                proof_origin_snapshot_id,
                proof_origin_version_id,
                proof_witness_sha256,
                proof_origin_version_valid,
                proof_source_version_valid,
                job_witness_json,
                job_code_identity_json,
                has_deleted_handle,
                has_non_done_shard,
            ) = row
            origin_attempt = (
                OriginAttempt(
                    workflow_id=origin_workflow_id,
                    case_id=origin_case_id,
                    version_id=origin_version_id,
                    case_revision=origin_case_revision,
                )
                if origin_workflow_id is not None
                else None
            )
            proof = (
                InheritanceProof(
                    source_snapshot_id=proof_source_snapshot_id,
                    source_version_id=proof_source_version_id,
                    origin_snapshot_id=proof_origin_snapshot_id,
                    origin_version_id=proof_origin_version_id,
                    witness_sha256=proof_witness_sha256,
                )
                if proof_origin_snapshot_id is not None
                else None
            )
            resolved_origin_version = resolve_member_origin_version(
                workflow_id=self.snapshot.workflow_id,
                case_id=self.snapshot.case_id,
                parent_snapshot_id=source_id,
                parent_version_id=parent_version_id,
                parent_revisions={parent_case_revision}
                if parent_case_revision is not None
                else set(),
                parent_mode=parent_mode,
                parent_target_node_id=parent_target_node_id,
                graph_node_id=node.id,
                job_id=jid,
                job_workflow_id=job_workflow_id,
                job_graph_node_id=job_graph_node_id,
                job_snapshot_id=job_snapshot_id,
                job_state=job_state,
                job_reused_from_job_id=job_reused_from_job_id,
                job_algorithm_name=job_algorithm_name,
                job_algorithm_version=job_algorithm_version,
                has_deleted_handle=bool(has_deleted_handle),
                has_non_done_shard=bool(has_non_done_shard),
                origin=origin_attempt,
                origin_snapshot_exists=bool(origin_snapshot_exists),
                proof=proof,
                proof_origin_version_valid=bool(proof_origin_version_valid),
                proof_source_version_valid=bool(proof_source_version_valid),
                job_witness_json=job_witness_json,
                job_code_identity_json=job_code_identity_json,
                expected_node=None,
                require_same_version_or_proof=False,
            )
            if not resolved_origin_version:
                return False
            origin = (job_snapshot_id, resolved_origin_version)
            await validate_snapshot_writable(conn, sid)
            await validate_job_references(conn, [jid])
            addresses = [*evidence["inputs"].values(), *evidence["outputs"].values()]
            await validate_input_references(conn, [entry[0] for entry in addresses])
            for hid, producer, device, path, revision in addresses:
                async with conn.execute(
                    "SELECT job_id,node_id,path,location_version FROM handles "
                    "WHERE handle_id=? AND deleted_ts IS NULL",
                    (hid,),
                ) as cursor:
                    row = await cursor.fetchone()
                if row is None or tuple(row) != (producer, device, path, revision):
                    return False
            await conn.execute(
                "INSERT INTO snapshot_jobs (snapshot_id,job_id,graph_node_id) VALUES (?,?,?)",
                (sid, jid, node.id),
            )
            await conn.execute(
                "INSERT INTO case_inherited_nodes VALUES (?,?,?,?,?,?,?,?)",
                (sid, node.id, jid, source_id, source_version, *origin, digest(evidence)),
            )
            return True

        try:
            return await self.app.state.db.write(record)
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            return False  # Cleanup won the race; let the normal executor run.

    async def before(self, node, pack, inputs):
        """Return inherited outputs or the pre-execution witness for a real job."""
        if not pack or not opted_in(node.code_identity or {}):
            return None, None
        job = self.candidates.get(node.id)
        if (
            job
            and job["output_handles"]
            and job["input_handles"] == inputs
            and job["node_id"] == node.assigned_node_id
            and package_key(job["algorithm_name"], job["algorithm_version"])
            == package_key(node.algorithm_name, node.algorithm_version)
            and digest(job["params"]) == digest(node.params)
        ):
            async with (
                self.app.state.db.read() as conn,
                conn.execute(
                    "SELECT witness_json FROM case_job_witnesses WHERE job_id=?", (job["job_id"],)
                ) as cursor,
            ):
                stored = await cursor.fetchone()
            if stored:
                current = await self._observe(node, pack, inputs, job["output_handles"])
                if (
                    current
                    and current == json.loads(stored[0])
                    and await self._inherit(node, job, current)
                ):
                    return job["output_handles"], None
        return None, await self._observe(node, pack, inputs, {})

    async def after(self, node, pack, job_id, inputs, outputs, before):
        if before is None or not outputs:
            return
        current = await self._observe(node, pack, inputs, outputs)
        if (
            current is None
            or any(before[key] != current[key] for key in ("runtime", "node", "inputs"))
            or any(
                current["identities"].get(path) != identity
                for path, identity in before["identities"].items()
            )
            or any(address[1] != job_id for address in current["outputs"].values())
        ):
            return

        async def write(conn):
            await conn.execute(
                "INSERT INTO case_job_witnesses VALUES (?,?)", (job_id, json.dumps(current))
            )

        await self.app.state.db.write(write)
