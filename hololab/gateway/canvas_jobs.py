"""Draft evidence selection; never changes frozen run membership."""

import asyncio
import json
import time
from collections import defaultdict
from functools import partial

from anyio import to_thread
from fastapi import HTTPException

from hololab.constants import is_conditional, is_constant, is_portal
from hololab.gateway.adoption_evidence import verified_adoptions
from hololab.gateway.conditional import (
    resolve_effective_source,
    resolve_graph_routing,
)
from hololab.gateway.parameter_comparison import parameter_comparison_batch, parameters_equal
from hololab.gateway.preparation import (
    changed_nodes,
    comparison_params,
    historical_execution,
)
from hololab.gateway.workflows import topological_order
from hololab.package_identity import same_package


async def canvas_state(app, workflow_id, row):
    """Coalesce first-paint requests and reuse completed evidence for one second."""
    cache = getattr(app.state, "canvas_state_cache", None)
    if cache is None:
        cache = app.state.canvas_state_cache = {}
    cached = cache.get(workflow_id)
    if cached and cached[0] == row.updated_ts and time.monotonic() - cached[1] < 1.0:
        return cached[2]
    pending = getattr(app.state, "canvas_state_pending", None)
    if pending is None:
        pending = app.state.canvas_state_pending = {}
    flight = pending.get(workflow_id)
    if flight is None or flight[0] != row.updated_ts:

        async def compute():
            from hololab.gateway.preparation import analyze_execution

            evidence = await analyze_execution(app, workflow_id, row.graph, display_only=True)
            # First paint does not need full jobs, prepared graphs or catalogues.
            fields = (
                "job_id",
                "graph_node_id",
                "parent_job_id",
                "shard_element_id",
                "shard_element_ids",
                "state",
                "progress",
                "expected_shards",
                "node_id",
                "workflow_id",
                "snapshot_id",
                "created_ts",
                "started_ts",
                "updated_ts",
                "fail_reason",
                "output_handles",
                "historical_only",
            )
            result = {
                "canvas_jobs": [
                    {key: job[key] for key in fields if key in job}
                    for job in evidence["canvas_jobs"]
                ],
                "staleness": evidence["staleness"],
                "issues": evidence["issues"],
            }
            # A cold computation may itself exceed the TTL. Timestamp its
            # completion so the first hot request can actually reuse it.
            if pending.get(workflow_id) == (row.updated_ts, asyncio.current_task()):
                cache[workflow_id] = (row.updated_ts, time.monotonic(), result)
            return result

        task = asyncio.create_task(compute())
        flight = pending[workflow_id] = (row.updated_ts, task)

        def finished(completed):
            if pending.get(workflow_id) == flight:
                pending.pop(workflow_id, None)
            if not completed.cancelled():
                completed.exception()  # Also retrieve errors after a client disconnects.

        task.add_done_callback(finished)
    # One disconnected browser must not cancel another browser's shared work.
    return await asyncio.shield(flight[1])


@parameter_comparison_batch()
def select_canvas_jobs(
    graph,
    candidates,
    sources,
    *,
    adoptions=None,
    accepted_adoptions=None,
    invalid_by_source=None,
):
    """Select one compatible generation per slot, including in-flight attempts.

    candidates are newest-first (snapshot, then parent job creation). Absence in
    a newer snapshot is not invalidation. Configuration and producer identity
    are: a downstream result cannot be combined with a different upstream job.
    Never fall back to an older success after a newer attempt is invalid/failed.
    """
    from hololab.gateway.conditional import (
        downstream_closures_within_branches,
        is_unselected_if_input_edge,
    )

    routing = resolve_graph_routing(graph, use_frozen=True)
    chosen = {}
    for sid, job in candidates:
        chosen.setdefault(job["graph_node_id"], (sid, job))
    accepted = {}
    if invalid_by_source is None:
        invalid_by_source = {}
        for sid, (frozen, _) in sources.items():
            dirty = changed_nodes(graph, frozen)
            dirty |= downstream_closures_within_branches(
                graph, dirty, routing
            ) | downstream_closures_within_branches(frozen, dirty)
            invalid_by_source[sid] = dirty
    nodes = {n.id: n for n in graph.nodes}
    incoming = defaultdict(list)
    for edge in graph.edges:
        if is_unselected_if_input_edge(graph, routing, edge, node_by_id=nodes):
            continue
        incoming[edge.target].append(edge)
    parents_by_source = {}
    for nid in topological_order(graph):
        if nid not in chosen:
            continue
        sid, job = chosen[nid]
        if nid in invalid_by_source[sid]:
            continue
        frozen, source_jobs = sources[sid]
        old = next((node for node in frozen.nodes if node.id == nid), None)
        if old is None:
            continue
        if "params" in job and not parameters_equal(
            graph,
            nodes[nid],
            frozen,
            old,
            comparison_params(graph, nodes[nid], frozen, old),
            job["params"],
        ):
            continue
        adopted = None
        if not same_package(
            job.get("algorithm_name", old.algorithm_name),
            job.get("algorithm_version", old.algorithm_version),
            nodes[nid].algorithm_name,
            nodes[nid].algorithm_version,
        ):
            adopted = (adoptions or {}).get((sid, nid))
            if adopted is None:
                continue
        if sid not in parents_by_source:
            parents_by_source[sid] = {
                j["graph_node_id"]: j
                for j in sorted(source_jobs, key=lambda j: (j.get("created_ts", 0), j["job_id"]))
                if not j.get("parent_job_id")
            }
        source_parents = parents_by_source[sid]
        valid = True
        inputs = {}
        for edge in incoming[nid]:
            resolved = resolve_effective_source(graph, routing, edge.source, edge.sourceHandle)
            if resolved is None:
                valid = False
                break
            src_id, src_port = resolved
            if is_constant(nodes[src_id]):
                continue
            upstream = accepted.get(src_id)
            recorded = source_parents.get(src_id)
            if adopted:
                # The exact handle on each frozen producer must still be
                # available through the same selected upstream generation.
                port = src_port
                handle = (upstream[1].get("output_handles") or {}).get(port) if upstream else None
                if (
                    not upstream
                    or not recorded
                    or upstream[1]["state"] != "done"
                    or upstream[1]["job_id"] != recorded["job_id"]
                    or not handle
                    or handle != (recorded.get("output_handles") or {}).get(port)
                    or (upstream[1].get("output_handle_states") or {}).get(port) == "deleted"
                    or edge.targetHandle in inputs
                ):
                    valid = False
                    break
                inputs[edge.targetHandle] = handle
                continue
            # Some older runs froze explicit input receipts instead of recording
            # the parent in membership. Accept only the recorded producer AND handle.
            if not recorded and upstream:
                receipt = (frozen.execution or {}).get("historical_input_reference") or {}
                origin = (receipt.get("origins") or {}).get(edge.targetHandle) or {}
                handle = (upstream[1].get("output_handles") or {}).get(src_port)
                if (
                    receipt.get("consumer") == nid
                    and origin.get("job_id") == upstream[1]["job_id"]
                    and origin.get("version") == upstream[1].get("algorithm_version")
                    and handle
                    and handle == (receipt.get("handles") or {}).get(edge.targetHandle)
                    and handle == (job.get("input_handles") or {}).get(edge.targetHandle)
                ):
                    continue
            if not upstream or not recorded or upstream[1]["job_id"] != recorded["job_id"]:
                valid = False
                break
        if valid and (adopted is None or inputs == adopted["inputs"]):
            accepted[nid] = (sid, job)
            if adopted is not None and accepted_adoptions is not None:
                accepted_adoptions[nid] = adopted
    result = []
    for sid, parent in accepted.values():
        # Only this parent's shards; older generations cannot contaminate status.
        for job in sources[sid][1]:
            if job["job_id"] == parent["job_id"] or job.get("parent_job_id") == parent["job_id"]:
                result.append({**job, "snapshot_id": sid})
    return result


async def canvas_jobs(
    app, workflow_id, graph, *, accepted_adoptions=None, for_display=False, required_slots=None
):
    from hololab.gateway.conditional import is_unselected_if_input_edge
    from hololab.gateway.portals import portal_virtual_links

    routing = resolve_graph_routing(graph, use_frozen=True)
    node_map = {n.id: n for n in graph.nodes}
    graph_slots = {
        node.id for node in graph.nodes if not is_conditional(node) and not is_portal(node)
    }
    live_slots = graph_slots
    if required_slots is not None:
        # Retained results still need their exact upstream generations.
        incoming = defaultdict(set)
        for edge in graph.edges:
            if is_unselected_if_input_edge(graph, routing, edge, node_by_id=node_map):
                continue
            incoming[edge.target].add(edge.source)
        for src_id, dst_id in portal_virtual_links(graph, node_by_id=node_map):
            incoming[dst_id].add(src_id)
        all_nodes = set(node_map)
        reached = all_nodes & required_slots
        pending = list(reached)
        while pending:
            upstream = (incoming[pending.pop()] & all_nodes) - reached
            reached.update(upstream)
            pending.extend(upstream)
        live_slots = reached & graph_slots
    if not live_slots:
        return []
    # Both callers use the same evidence-only projection; this keyword
    # remains compatible with the deployed display caller.
    # Rank all history without a UI-sized window. Only hydrate snapshots that
    # supply a winning parent, not every snapshot's handles.
    async with (
        app.state.db.read() as conn,
        conn.execute(
            """
        WITH ranked AS (
          SELECT sj.snapshot_id, sj.graph_node_id, sj.job_id,
                 ROW_NUMBER() OVER (PARTITION BY sj.graph_node_id
                   ORDER BY s.created_ts DESC, j.created_ts DESC, j.job_id DESC) rn
          FROM snapshot_jobs sj JOIN snapshots s ON s.snapshot_id=sj.snapshot_id
          JOIN jobs j ON j.job_id=sj.job_id
          WHERE s.workflow_id=? AND s.case_id IS NULL AND j.parent_job_id IS NULL
            AND sj.graph_node_id IN (SELECT value FROM json_each(?))
        ) SELECT snapshot_id, graph_node_id, job_id FROM ranked WHERE rn=1
    """,
            (workflow_id, json.dumps(sorted(live_slots))),
        ) as cur,
    ):
        rows = await cur.fetchall()

    # A removed slot cannot supply a current candidate. Keep complete
    # membership in each retained source so provenance checks still see all
    # of its original upstream jobs and shards.
    source_ids = list(dict.fromkeys(row[0] for row in rows))

    snapshots, jobs = await asyncio.gather(
        app.state.workflows.get_snapshots_for_selection(source_ids),
        app.state.jobs_store.list_by_snapshots(source_ids),
    )
    # Legacy graphs can await their original job evidence. Keep those
    # lookups independent even though the initial hydration is batched.
    frozen = await asyncio.gather(
        *(historical_execution(app, snapshots[sid], for_selection=True) for sid in source_ids)
    )
    sources = {
        sid: (frozen_graph, jobs[sid]) for sid, frozen_graph in zip(source_ids, frozen, strict=True)
    }
    candidates = []
    for sid, _nid, jid in rows:
        job = next((j for j in sources[sid][1] if j["job_id"] == jid), None)
        if job:
            candidates.append((sid, job))
    adoptions = await verified_adoptions(app, workflow_id, graph, candidates, sources)
    # Only immutable history and request-local projections enter the worker.
    # Registration, adoption verification and snapshot commits stay on the loop.
    return await to_thread.run_sync(
        partial(
            select_canvas_jobs,
            graph,
            candidates,
            sources,
            adoptions=adoptions,
            accepted_adoptions=accepted_adoptions,
        )
    )


async def _fork_parent_version(conn, workflow_id, parent_id):
    rows = await conn.execute_fetchall(
        "SELECT graph_json FROM snapshots WHERE workflow_id=? AND snapshot_id=?",
        (workflow_id, parent_id),
    )
    if not rows:
        raise HTTPException(409, "Fork parent was removed")
    membership = await conn.execute_fetchall(
        """
        SELECT sj.graph_node_id,j.job_id,j.state
        FROM snapshot_jobs sj JOIN jobs j USING (job_id)
        WHERE sj.snapshot_id=? ORDER BY sj.graph_node_id,j.job_id
        """,
        (parent_id,),
    )
    return rows[0][0], membership


async def fork_parent_members(app, workflow_id, graph, baseline, frozen, cleared, changed):
    """Read one parent version, and return a guard for publishing that exact view."""
    parent_id = baseline.snapshot_id
    async with app.state.db.read() as conn:
        version = await _fork_parent_version(conn, workflow_id, parent_id)
        if version[0] != baseline.stored_graph_json:
            raise HTTPException(409, "Fork parent changed")
        hydrated = await app.state.jobs_store.list_by_snapshots(
            [parent_id],
            connection=conn,
            members_only=True,
        )
    jobs = hydrated[parent_id]
    sources = {parent_id: (frozen, jobs)}
    newest = {}
    for job in sorted(jobs, key=lambda entry: (entry["created_ts"], entry["job_id"])):
        if not job.get("parent_job_id"):
            newest[job["graph_node_id"]] = job
    candidates = [
        (parent_id, job)
        for job in newest.values()
        if "deleted" not in job.get("output_handle_states", {}).values()
    ]
    verified = await verified_adoptions(app, workflow_id, graph, candidates, sources)
    accepted_adoptions = {}
    selected = await to_thread.run_sync(
        partial(
            select_canvas_jobs,
            graph,
            candidates,
            sources,
            adoptions=verified,
            accepted_adoptions=accepted_adoptions,
            invalid_by_source=None if changed is None else {parent_id: changed},
        )
    )
    inherited = {
        slot: receipt for slot, receipt in accepted_adoptions.items() if slot not in cleared
    }
    # Keep the actual parent membership, including a legacy explicit reference.
    # Never turn a reference into a new attribution to an absent origin.
    members = [
        (job["job_id"], job["graph_node_id"])
        for job in selected
        if job["graph_node_id"] not in cleared
    ]

    async def check_version(conn):
        if await _fork_parent_version(conn, workflow_id, parent_id) != version:
            raise HTTPException(409, "Fork parent changed")
        if inherited:
            latest = await verified_adoptions(
                app,
                workflow_id,
                graph,
                candidates,
                sources,
                connection=conn,
            )
            if any(latest.get((parent_id, slot)) != receipt for slot, receipt in inherited.items()):
                raise HTTPException(409, "Fork adoption changed")

    ready_slots = {
        job["graph_node_id"]
        for job in selected
        if not job.get("parent_job_id")
        and job["state"] == "done"
        and job["graph_node_id"] not in cleared
    }
    return members, inherited, ready_slots, check_version


async def materialization_members(app, selected, cleared):
    """Resolve inherited membership to original producer IDs."""
    cleared = set(cleared)
    parents = [
        job
        for job in selected
        if not job.get("parent_job_id") and job.get("graph_node_id") not in cleared
    ]
    # Historical rerun rows are pointers, not artifact producers.  Preserve
    # the many-to-many membership on the origin job just as rerun-from did.
    from fastapi import HTTPException

    db = getattr(app.state, "db", None)
    lineage_links: dict[str, str | None] = {}
    if db is not None and parents:
        pending = {job["job_id"] for job in parents}
        async with db.read() as conn:
            while pending:
                batch = sorted(pending)
                pending = set()
                placeholders = ",".join("?" for _ in batch)
                async with conn.execute(
                    f"SELECT job_id, reused_from_job_id, parent_job_id FROM jobs WHERE job_id IN ({placeholders})",
                    batch,
                ) as cur:
                    rows = await cur.fetchall()
                for jid, reused, parent in rows:
                    related = reused or parent
                    lineage_links[jid] = related
                    if related and related not in lineage_links:
                        pending.add(related)
                for jid in batch:
                    lineage_links.setdefault(jid, None)

    materialized = []
    for job in parents:
        origin_id = job["job_id"]
        seen = set()
        while True:
            if origin_id in seen:
                raise HTTPException(409, "artifact producer lineage contains a cycle")
            seen.add(origin_id)
            if db is not None:
                related = lineage_links.get(origin_id)
            else:
                origin = await app.state.jobs_store.get(origin_id)
                related = (origin.reused_from_job_id or origin.parent_job_id) if origin else None
            if not related:
                break
            origin_id = related
        materialized.append({**job, "job_id": origin_id})
    return materialized


async def materialize_current_results(
    app,
    workflow_id,
    graph,
    snapshot_id,
    *,
    cleared,
    selected=None,
    include_outputs: bool = True,
):
    """Make one new snapshot's membership match the canvas result set.

    ``canvas_jobs`` is the pre-existing authority for a node's *current
    effective result*.  A run clears its requested topology region; every
    other completed effective result, including one selected from a sibling
    branch, is attributed to the new snapshot by original job id.
    """
    if selected is None:
        selected = await canvas_jobs(app, workflow_id, graph)
    materialized = await materialization_members(app, selected, cleared)
    db = getattr(app.state, "db", None)
    await app.state.snapshot_jobs.attribute_many(
        snapshot_id,
        [(job["job_id"], job["graph_node_id"]) for job in materialized],
    )
    if not include_outputs:
        return {}
    outputs = {}
    done_jobs = [job for job in materialized if job.get("state") == "done"]
    if db is not None and done_jobs:
        done_ids = sorted({job["job_id"] for job in done_jobs})
        placeholders = ",".join("?" for _ in done_ids)
        handles_by_job: dict[str, dict[str, str]] = {}
        async with (
            db.read() as conn,
            conn.execute(
                f"SELECT job_id, output_port_name, handle_id FROM handles WHERE job_id IN ({placeholders})",
                done_ids,
            ) as cur,
        ):
            for jid, port_name, handle_id in await cur.fetchall():
                if port_name:
                    handles_by_job.setdefault(jid, {})[port_name] = handle_id
        for job in done_jobs:
            outputs[job["graph_node_id"]] = dict(handles_by_job.get(job["job_id"], {}))
    else:
        for job in done_jobs:
            produced = await app.state.handles.list_by_job(job["job_id"])
            outputs[job["graph_node_id"]] = {
                handle.output_port_name: handle.handle_id
                for handle in produced
                if handle.output_port_name
            }
    return outputs
