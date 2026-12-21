"""Read and verify cross-version attribution recorded by zero-execution runs."""

import json
from contextlib import nullcontext

from hololab.package_identity import package_key


def adoption_records(graph):
    execution = graph.execution or {}
    direct = execution.get("result_adoption")
    if isinstance(direct, dict) and direct.get("kind") == "zero_execution":
        records = direct.get("sources")
    elif "inherited_adoptions" in execution:
        # An explicit empty map supersedes historical evidence.
        records = execution["inherited_adoptions"]
    else:
        # Continue used to save the original Fork evidence only in the first
        # entry. Later submissions in this list cannot authorize an adoption.
        history = execution.get("continuation_evidence")
        records = (
            history[0].get("inherited_adoptions")
            if isinstance(history, list) and len(history) >= 2 and isinstance(history[0], dict)
            else None
        )
    return records if isinstance(records, dict) else {}


def _pack(catalog, node):
    key = package_key(node.algorithm_name, node.algorithm_version)
    return next(
        (p for p in catalog if package_key(p["name"], p["version"]) == key),
        {},
    )


def _installation_matches(pack, node_id, sha):
    locations = pack.get("locations_by_node", {}).get(node_id, [])
    installed = [loc.get("code_sha256") for loc in locations if loc.get("effective")]
    return installed == [sha] and pack.get("code_sha256") == sha


def _matches(graph, target, job, record):
    keys = (
        "job",
        "source_snapshot",
        "membership",
        "producer_version",
        "producer_sha",
        "target_version",
        "target_sha",
    )
    if not isinstance(record, dict) or any(
        not isinstance(record.get(key), str) or not record[key] for key in keys
    ):
        return False
    if (
        target.kind != "algorithm"
        or target.arrayed_toggle
        or target.port_values
        or target.param_bindings
        or target.local_params
        or job.get("state") != "done"
        or job.get("parent_job_id")
        or job.get("reused_from_job_id")
        or job.get("algorithm_name") != target.algorithm_name
        or job.get("node_id") != target.assigned_node_id
        or record["job"] != job["job_id"]
        or record["target_version"] != target.algorithm_version
        or record["producer_version"] != job.get("algorithm_version")
        or not isinstance(record.get("inputs"), dict)
        or not isinstance(record.get("outputs"), dict)
        or not record["outputs"]
        or record["inputs"] != job.get("input_handles")
        or record["outputs"] != job.get("output_handles")
    ):
        return False
    pack = _pack((graph.execution or {}).get("packs", []), target)
    return (
        _installation_matches(pack, target.assigned_node_id, record["target_sha"])
        and record["outputs"].keys() == pack.get("outputs", {}).keys()
    )


async def verified_adoptions(app, workflow_id, graph, candidates, sources, *, connection=None):
    """Require an extant, matching authorization and real producer membership.

    A copied receipt in a snapshot is only a reference to authority. Deleting
    the zero-execution authorization or tombstoning an output revokes its use
    by the current canvas while leaving historical membership alone.
    """
    nodes = {node.id: node for node in graph.nodes}
    records_by_snapshot = {sid: adoption_records(frozen) for sid, (frozen, _) in sources.items()}
    requests = []
    for sid, job in candidates:
        nid = job["graph_node_id"]
        target = nodes.get(nid)
        record = records_by_snapshot[sid].get(nid)
        if (
            target
            and job.get("algorithm_version") != target.algorithm_version
            and _matches(graph, target, job, record)
        ):
            requests.append((sid, nid, job, target, record))
    if not requests:
        return {}

    # A frozen rerun can supply a historical catalog as its graph evidence.
    # Its adoption still requires the currently installed target identity.
    from hololab.gateway.preparation import async_catalog_for_keys

    target_keys = {
        package_key(target.algorithm_name, target.algorithm_version)
        for _, _, _, target, _ in requests
    }
    live_catalog = await async_catalog_for_keys(app.state.registry, target_keys)
    verified = {}
    async with app.state.db.read() if connection is None else nullcontext(connection) as conn:
        # An operator adoption carries the submitted draft CAS timestamp and
        # originates no jobs. Legacy rerun clones may carry result_adoption,
        # but historical_execution removes the CAS timestamp before cloning.
        async with conn.execute(
            """
            SELECT s.created_ts, sj.graph_node_id, sj.job_id, evidence.value
              FROM snapshots s JOIN snapshot_jobs sj USING (snapshot_id)
              JOIN json_each(s.graph_json, '$.execution.result_adoption.sources') evidence
                ON evidence.key=sj.graph_node_id
             WHERE s.workflow_id=? AND evidence.type='object'
               AND s.graph_json ->> '$.execution.result_adoption.kind'='zero_execution'
               AND json_type(s.graph_json, '$.execution.draft_updated_ts') IN ('real', 'integer')
               AND NOT EXISTS (SELECT 1 FROM jobs produced WHERE produced.snapshot_id=s.snapshot_id)
            """,
            (workflow_id,),
        ) as cursor:
            authorizations = {}
            for created, nid, jid, raw in await cursor.fetchall():
                authorizations.setdefault((nid, jid), []).append((created, json.loads(raw)))

        slots = {nid for _, nid, _, _, _ in requests}
        placeholders = ",".join("?" for _ in slots)
        async with conn.execute(
            f"""
            SELECT graph_node_id, MAX(created_ts) FROM jobs
             WHERE workflow_id=? AND parent_job_id IS NULL
               AND graph_node_id IN ({placeholders})
             GROUP BY graph_node_id
            """,
            (workflow_id, *slots),
        ) as cursor:
            latest_attempts = dict(await cursor.fetchall())

        for sid, nid, job, target, record in requests:
            pack = _pack(live_catalog, target)
            if not _installation_matches(pack, target.assigned_node_id, record["target_sha"]):
                continue
            jid = job["job_id"]
            # The origin Run may have been deleted with the original job
            # surviving through another Run's real membership.
            async with conn.execute(
                """
                SELECT current.created_ts, code.record_json ->> '$.sha256'
                  FROM jobs j
                  JOIN job_code_identities code USING (job_id)
                  LEFT JOIN snapshots origin ON origin.snapshot_id=j.snapshot_id
                  JOIN snapshot_jobs receipt ON receipt.job_id=j.job_id AND receipt.graph_node_id=j.graph_node_id
                  JOIN snapshots source ON source.snapshot_id=receipt.snapshot_id
                  JOIN snapshot_jobs member ON member.job_id=j.job_id AND member.graph_node_id=j.graph_node_id
                  JOIN snapshots current ON current.snapshot_id=member.snapshot_id
                 WHERE j.job_id=? AND j.graph_node_id=? AND j.workflow_id=?
                   AND j.snapshot_id=? AND source.snapshot_id=? AND current.snapshot_id=?
                   AND (origin.workflow_id IS NULL OR origin.workflow_id=j.workflow_id)
                   AND source.workflow_id=j.workflow_id
                   AND current.workflow_id=j.workflow_id AND j.state='done'
                   AND j.parent_job_id IS NULL AND j.reused_from_job_id IS NULL
                """,
                (jid, nid, workflow_id, record["source_snapshot"], record["membership"], sid),
            ) as cursor:
                producer = await cursor.fetchone()
            if (
                not producer
                or producer[1] != record["producer_sha"]
                or not any(
                    stamp <= producer[0] and latest_attempts[nid] <= stamp and recorded == record
                    for stamp, recorded in authorizations.get((nid, jid), ())
                )
            ):
                continue
            async with conn.execute(
                """
                SELECT output_port_name, handle_id, tags_json, deleted_ts, node_id
                  FROM handles WHERE job_id=? AND output_port_name IS NOT NULL
                """,
                (jid,),
            ) as cursor:
                outputs = await cursor.fetchall()
            declaration = pack["outputs"]
            if len(outputs) != len(record["outputs"]) or any(
                record["outputs"].get(port) != handle
                or deleted is not None
                or worker != job["node_id"]
                or port not in declaration
                or set(json.loads(tags)) != set(declaration[port]["tags"])
                for port, handle, tags, deleted, worker in outputs
            ):
                continue
            verified[sid, nid] = record
    return verified
