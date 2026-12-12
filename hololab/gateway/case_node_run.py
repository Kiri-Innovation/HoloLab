"""Single-node Case runs over exact, immutable Case/version membership."""

import time

from fastapi import HTTPException

from hololab.constants import is_constant
from hololab.gateway.artifact_lifecycle import validate_input_references
from hololab.gateway.case_reuse import CaseReuse
from hololab.gateway.cases import fetch
from hololab.gateway.execution import run_snapshot
from hololab.gateway.preparation import digest, prepare_execution, validate_prepared_graph
from hololab.gateway.run_timing import publish_job_link, take_case_timing
from hololab.gateway.workflows import downstream_closures, is_task_node
from hololab.logging import get_logger


async def run_case_node(
    app, workflow_id, attempt_id, case_id, definition, values, target, published
):
    started = time.monotonic()
    timing = take_case_timing(app, attempt_id)
    graph = definition.model_copy(deep=True)
    graph.variable_values = values
    prepared = await prepare_execution(
        app, graph, required={target}, timing_id=timing[0] if timing else None
    )
    prepared_at = time.monotonic()
    if target not in prepared.execution["prepared_nodes"]:
        message = next(
            (
                issue["message"]
                for issue in prepared.execution["issues"]
                if issue.get("node_id") == target
            ),
            "无法准备此节点",
        )
        raise ValueError(message)
    nodes = {node.id: node for node in prepared.nodes}
    # Keep global structural checks and the target's input/type checks. Other
    # tasks' device availability and unconnected inputs must not block this job.
    incoming = [edge for edge in prepared.edges if edge.target == target]
    relevant = {"graph", f"node:{target}", *(f"edge:{edge.id}" for edge in incoming)}
    try:
        validate_prepared_graph(app.state.registry, prepared)
    except HTTPException as exc:
        issues = [issue for issue in exc.detail["issues"] if issue["where"] in relevant]
        if issues:
            raise ValueError("\n".join(issue["message"] for issue in issues)) from exc
    if nodes[target].kind == "algorithm":
        expected = next(node.code_identity for node in definition.nodes if node.id == target)
        sha = (expected or {}).get("sha256")
        if not sha or (nodes[target].code_identity or {}).get("sha256") != sha:
            raise ValueError(f"{target}: 无法核实所选版本的代码。请检查节点所用的 Pack")

    async with app.state.db.read() as conn:
        (current,) = await fetch(
            conn,
            "SELECT version_id,case_revision FROM case_attempts WHERE attempt_id=?",
            (attempt_id,),
        )
        version, revision = current
        parents = await fetch(
            conn,
            """
            SELECT snapshot_id FROM case_attempts
            WHERE workflow_id=? AND case_id=? AND version_id=? AND case_revision=?
              AND rowid < (SELECT rowid FROM case_attempts WHERE attempt_id=?)
              AND (target_node_id IS NULL OR snapshot_published=1)
            ORDER BY rowid DESC LIMIT 1
            """,
            (workflow_id, case_id, version, revision, attempt_id),
        )
        parent = parents[0][0] if parents else None
        members = await fetch(
            conn,
            """
            SELECT sj.graph_node_id,j.job_id,j.snapshot_id,origin.version_id,
                   (j.state='done' AND j.reused_from_job_id IS NULL
                    AND origin.workflow_id=? AND origin.case_id=?
                    AND ((origin.version_id=? AND origin.case_revision=?)
                         OR (proof.origin_snapshot_id=j.snapshot_id
                             AND proof.origin_version_id=origin.version_id))
                    AND NOT EXISTS (SELECT 1 FROM handles h
                                    WHERE h.job_id=j.job_id AND h.deleted_ts IS NOT NULL))
            FROM snapshot_jobs sj JOIN jobs j USING (job_id)
            LEFT JOIN case_attempts origin ON origin.snapshot_id=j.snapshot_id
            LEFT JOIN case_inherited_nodes proof
              ON proof.snapshot_id=sj.snapshot_id AND proof.graph_node_id=sj.graph_node_id
              AND proof.job_id=sj.job_id
            WHERE sj.snapshot_id=? AND j.parent_job_id IS NULL
            ORDER BY j.created_ts,j.job_id
            """,
            (workflow_id, case_id, version, revision, parent),
        )
        # A prior whole-graph incremental run can already have attested an
        # older origin into this exact parent. Keep that evidence and origin;
        # never attempt cross-version adoption during a manual run.
        latest = {
            node: (job, origin, origin_version, eligible)
            for node, job, origin, origin_version, eligible in members
        }
        unavailable = {
            node.id
            for node in prepared.nodes
            if is_task_node(node) and not latest.get(node.id, (None, None, None, False))[3]
        }
        invalidated = downstream_closures(prepared, {target, *unavailable})
        retained = {
            node: (job, origin, origin_version)
            for node, (job, origin, origin_version, eligible) in latest.items()
            if eligible and node in nodes and node not in invalidated
        }
        outputs = {}
        for edge in incoming:
            if is_constant(nodes[edge.source]):
                continue
            producer = retained.get(edge.source)
            rows = (
                await fetch(
                    conn,
                    """
                SELECT handle_id FROM handles
                WHERE job_id=? AND output_port_name=? AND deleted_ts IS NULL
                """,
                    (producer[0], edge.sourceHandle),
                )
                if producer
                else []
            )
            if len(rows) != 1:
                raise ValueError(
                    f"上游节点 {edge.source} 的 {edge.sourceHandle} 没有可用结果。"
                    "请先在当前 Case、当前变量和版本下运行该上游节点后重试。"
                )
            outputs.setdefault(edge.source, {})[edge.sourceHandle] = rows[0][0]

    async def record_lineage(conn):
        await validate_input_references(
            conn, [handle for ports in outputs.values() for handle in ports.values()]
        )
        await conn.execute(
            "UPDATE case_attempts SET snapshot_published=1 WHERE attempt_id=?", (attempt_id,)
        )

    snapshot = await app.state.workflows.create_snapshot(
        workflow_id=workflow_id,
        graph=prepared,
        case_attempt=(attempt_id, case_id),
        parent_snapshot_id=parent,
        check_fork_parent=record_lineage,
        inherited_members=[(job, node) for node, (job, _, _) in retained.items()],
        case_inheritance=[
            (
                node,
                job,
                parent,
                version,
                origin,
                origin_version,
                digest(
                    ["manual", workflow_id, case_id, version, revision, parent, node, job, origin]
                ),
            )
            for node, (job, origin, origin_version) in retained.items()
        ],
    )
    snapshot_at = time.monotonic()
    await published(snapshot.snapshot_id)

    def link(job_id):
        if timing:
            timing_id, request_id, entered = timing
            get_logger("gateway.case_timing").info(
                "Case node dispatch profile",
                timing_id=timing_id,
                request_id=request_id,
                job_id=job_id,
                attempt_id=attempt_id,
                snapshot_id=snapshot.snapshot_id,
                admission_to_worker_ms=round((started - entered) * 1000, 1),
                prepare_ms=round((prepared_at - started) * 1000, 1),
                lineage_ms=round((snapshot_at - prepared_at) * 1000, 1),
                launch_ms=round((time.monotonic() - snapshot_at) * 1000, 1),
            )
            publish_job_link(app.state.hub, timing_id, request_id, job_id)

    app.state.hub.case_snapshots[snapshot.snapshot_id] = case_id
    witness_only = CaseReuse(app, snapshot, None, {})
    await run_snapshot(
        app,
        snapshot_id=snapshot.snapshot_id,
        graph=snapshot.graph,
        workflow_id=workflow_id,
        skip_graph_nodes=set(nodes) - {target},
        seed_outputs=outputs,
        case_reuse=witness_only,
        on_job=link if timing else None,
    )
