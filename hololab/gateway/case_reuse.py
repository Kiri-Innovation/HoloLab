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


class CaseReuse:
    def __init__(self, app, snapshot, source, candidates):
        self.app = app
        self.snapshot = snapshot
        self.source = source
        self.candidates = candidates

    @classmethod
    async def for_attempt(cls, app, snapshot, attempt_id, mode):
        source = None
        candidates = {}
        if mode == "incremental":
            async with (
                app.state.db.read() as conn,
                conn.execute(
                    """
                    SELECT prior.snapshot_id, prior.version_id, prior.state
                    FROM case_attempts current JOIN case_attempts prior
                     ON prior.workflow_id=current.workflow_id AND prior.case_id=current.case_id
                    WHERE current.attempt_id=? AND prior.rowid<current.rowid
                    ORDER BY prior.rowid DESC LIMIT 1
                    """,
                    (attempt_id,),
                ) as cursor,
            ):
                previous = await cursor.fetchone()
            # A newer failed/incomplete attempt is a boundary. Never search
            # past it for an older success that appears compatible.
            if previous and previous[0] and previous[2] == "done":
                source = previous[:2]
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
                SELECT j.snapshot_id, COALESCE(inherited.origin_version_id, origin.version_id)
                FROM snapshot_jobs sj JOIN snapshots s USING (snapshot_id)
                JOIN jobs j USING (job_id)
                LEFT JOIN case_inherited_nodes inherited ON inherited.snapshot_id=sj.snapshot_id
                  AND inherited.graph_node_id=sj.graph_node_id AND inherited.job_id=j.job_id
                LEFT JOIN case_attempts origin ON origin.snapshot_id=j.snapshot_id
                  AND origin.workflow_id=s.workflow_id AND origin.case_id=s.case_id
                WHERE sj.snapshot_id=? AND sj.job_id=? AND sj.graph_node_id=?
                  AND s.workflow_id=? AND s.case_id=? AND j.workflow_id=s.workflow_id AND j.state='done'
                  AND j.parent_job_id IS NULL AND j.reused_from_job_id IS NULL
                """,
                (source_id, jid, node.id, self.snapshot.workflow_id, self.snapshot.case_id),
            ) as cursor:
                origin = await cursor.fetchone()
            if not origin or not all(origin):
                return False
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
