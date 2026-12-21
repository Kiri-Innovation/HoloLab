"""Sequential DAG executor for workflow snapshots.

Executes one snapshot start-to-finish: topologically sorts the algorithm
nodes, dispatches them one at a time to their assigned compute nodes, and
threads each upstream job's output handles into the downstream node's
``input_handles``. Stops on the first failure.

Concurrency: this MVP is deliberately sequential. A single ``WorkflowRunner``
runs one snapshot per call; multiple runs against the same gateway are fine
because each ``run_snapshot`` is a bounded coroutine and holds no global
state beyond the DB writes it makes.

arrayed<T> fan-out: when a graph node's pack is ``arrayable`` and the
per-node ``arrayed_toggle`` is on, the executor forks the single dispatch
into N shard jobs — one per element of the arrayed inputs — under a
coordinator "parent" job. All shards write into the parent's workspace
keyed by encoded list position, so the aggregate output directory grows naturally
as shards complete; the gateway registers one output handle per port
pointing at the aggregate dir.

Concurrency inside a fan-out is bounded by ``GraphNode.parallelism``
(default 1 = serial). Every shard row is created in ``PENDING`` upfront
so the snapshot detail endpoint sees the full row set from the first
frame; dispatch then goes through ``asyncio.Semaphore(parallelism)`` and
``asyncio.gather(..., return_exceptions=True)`` — one shard's failure
does NOT short-circuit the pool. The parent is marked ``FAILED`` once,
after every shard has reached a terminal state, so downstream nodes are
never triggered by a partially-succeeded fan-out.

Not covered here (see ``docs/workflow-schema.md#non-goals``): parallel
branches, retries, rerun-with-changes.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from hololab.array_positions import decode_position, encode_position, enumerate_array_entries
from hololab.gateway.case_reuse import CaseReuse
from hololab.gateway.handles import Handle, HandleBook
from hololab.gateway.hub import FrontendHub
from hololab.gateway.jobs import Job, JobState, JobStateMachine, event_from_transition
from hololab.gateway.parameter_comparison import requests_equal, strict_value_equal
from hololab.gateway.registry import JobsStore, NodeRegistry, SnapshotJobsStore
from hololab.gateway.workflows import (
    GraphNode,
    WorkflowGraph,
    execution_topological_order,
    packs_by_key_from_catalog,
    resolve_handle_output_tags,
)
from hololab.logging import get_logger
from hololab.package_identity import offered_identity, package_key, same_package
from hololab.protocol import JobAssign, JobFailReason, encode

log = get_logger("gateway.exec")


def _pack_declaration(pack: dict[str, Any]) -> dict[str, Any]:
    # Probe evidence is machine-local and mutable (including checked_at).
    # Refreshing it must not invalidate already-produced upstream artifacts.
    return {key: value for key, value in pack.items() if key != "environment_by_node"}


def _code_declaration(identity: dict[str, Any] | None) -> dict[str, Any] | None:
    if identity is None:
        return None
    # Scoped content and control-file hashes define code identity. Capture
    # time, environment, deployment paths and repository HEAD are provenance;
    # unrelated framework commits must not invalidate this package's output.
    return {key: identity.get(key) for key in ("format", "sha256", "controls")}


class WorkflowRunError(RuntimeError):
    """Raised for run-time problems (upstream failed, node dropped, timeout)."""


async def run_snapshot(
    app: FastAPI,
    *,
    snapshot_id: str,
    graph: WorkflowGraph,
    workflow_id: str,
    job_timeout_s: float = 24 * 3600,
    skip_graph_nodes: set[str] | None = None,
    seed_outputs: dict[str, dict[str, str]] | None = None,
    case_reuse: CaseReuse | None = None,
    on_job=None,
    explicit_target_node_id: str | None = None,
    include_inactive_nodes: set[str] | None = None,
) -> list[str]:
    """Execute a snapshot end-to-end. Returns the list of job ids in order.

    Assumes ``graph`` has already passed ``validate_snapshot`` — this function
    trusts every reference. Callers wire up validation in the REST handler.

    ``skip_graph_nodes`` + ``seed_outputs`` power the rerun-from-node
    flow. The endpoint creates ``reused_from_job_id`` rows for the
    upstream steps synchronously before returning, then hands us the
    set of ``graph_node_id`` to skip and their pre-known output handle
    map so downstream ``_wire_inputs`` finds its inputs immediately.
    """

    from hololab.gateway.conditional import (
        is_unselected_if_input_edge,
        resolve_effective_source,
        resolve_graph_routing,
        resolve_target_routing,
    )

    routing = resolve_graph_routing(graph, use_frozen=True)
    explicit_targets: set[str] = set(include_inactive_nodes or ())
    if explicit_target_node_id is not None:
        explicit_targets.add(explicit_target_node_id)
    effective_routing = routing
    for tid in explicit_targets:
        if tid in routing.inactive_nodes:
            effective_routing = resolve_target_routing(graph, tid, base_routing=effective_routing)
    order = execution_topological_order(graph)
    node_by_id = {n.id: n for n in graph.nodes}

    registry: NodeRegistry = app.state.registry
    store: JobsStore = app.state.jobs_store
    handles: HandleBook = app.state.handles
    hub: FrontendHub = app.state.hub
    snapshot_jobs: SnapshotJobsStore = app.state.snapshot_jobs

    # Lazy pack-catalog lookup — we only need it to check arrayable + per-port
    # arrayed flags for fan-out decisions. Built once per run, keyed by
    # (name, version), pointing at the raw catalog dicts. The catalog only
    # sees currently-connected nodes, which is exactly what snapshot
    # validation already required upstream.
    catalog_by_key: dict[tuple[str, str], dict[str, Any]] = {
        package_key(c["name"], c["version"]): c
        for c in (
            (graph.execution or {}).get("packs", []) if graph.execution else registry.catalog_json()
        )
    }

    skip = set(skip_graph_nodes or ()) | (set(routing.inactive_nodes) - explicit_targets)
    outputs_by_graph_node: dict[str, dict[str, str]] = dict(seed_outputs or {})
    job_ids: list[str] = []

    for graph_node_id in order:
        if graph_node_id in skip:
            continue

        gnode = node_by_id[graph_node_id]
        from hololab.constants import OPERATIONS, is_constant
        from hololab.gateway.constants import ensure_input

        for edge in graph.edges:
            if edge.target != graph_node_id or is_unselected_if_input_edge(
                graph, effective_routing, edge, node_by_id=node_by_id
            ):
                continue
            resolved = resolve_effective_source(
                graph, effective_routing, edge.source, edge.sourceHandle
            )
            source = node_by_id.get(resolved[0]) if resolved is not None else None
            if source and is_constant(source):
                outputs_by_graph_node[source.id] = {
                    OPERATIONS[source.operation][2]: await ensure_input(
                        app, snapshot_id, source, gnode
                    )
                }
        try:
            input_handles = _wire_inputs(
                gnode, graph, outputs_by_graph_node, routing=effective_routing
            )
        except WorkflowRunError:
            raise

        from hololab.gateway.constants import ensure_inline_inputs

        input_handles = await ensure_inline_inputs(app, snapshot_id, gnode, input_handles)
        pack_entry = catalog_by_key.get(package_key(gnode.algorithm_name, gnode.algorithm_version))
        needs_fanout = bool(
            gnode.arrayed_toggle and pack_entry is not None and pack_entry.get("arrayable", False)
        )

        if needs_fanout:
            parent_job_id, parent_outputs = await _run_fanout_node(
                app,
                snapshot_id=snapshot_id,
                workflow_id=workflow_id,
                gnode=gnode,
                pack_entry=pack_entry,
                input_handles=input_handles,
                graph=graph,
                job_timeout_s=job_timeout_s,
                on_job=on_job,
            )
            job_ids.append(parent_job_id)
            # Attribution already written at parent-job creation inside
            # ``_prepare_fanout`` (2026-09-22 refactor). The previous
            # post-completion attribute here is redundant under the new
            # invariant "one attribution per job, at creation".
            outputs_by_graph_node[graph_node_id] = parent_outputs
            continue

        witness = None
        if case_reuse is not None and gnode.kind == "algorithm":
            inherited, witness = await case_reuse.before(gnode, pack_entry, input_handles)
            if inherited is not None:
                outputs_by_graph_node[graph_node_id] = inherited
                continue
        job_id = await _dispatch_job(
            registry=registry,
            store=store,
            hub=hub,
            snapshot_id=snapshot_id,
            workflow_id=workflow_id,
            gnode=gnode,
            input_handles=input_handles,
            pack_entry=pack_entry,
            snapshot_jobs=snapshot_jobs,
            db=app.state.db,
        )
        if on_job is not None:
            on_job(job_id)
        job_ids.append(job_id)

        # Wait for terminal state.
        final = await _await_job_terminal(store, job_id, timeout_s=job_timeout_s)
        if final.state is not JobState.DONE:
            raise WorkflowRunError(
                f"job {job_id} for graph node {graph_node_id!r} finished in state "
                f"{final.state.value}"
            )

        # Attribution already written at creation inside ``_dispatch_job``
        # (2026-09-22 refactor). No explicit post-completion attribute
        # needed here — the sequential runner's downstream nodes will see
        # the attributed row + the now-DONE state via ``get_job_at`` +
        # ``jobs_store.get``.
        outputs = await _collect_output_handles(handles, job_id)
        outputs_by_graph_node[graph_node_id] = outputs
        if case_reuse is not None and witness is not None:
            await case_reuse.after(gnode, pack_entry, job_id, input_handles, outputs, witness)

    return job_ids


# ---------------------------------------------------------------------------
# arrayed<T> fan-out (M3)
# ---------------------------------------------------------------------------


@dataclass
class _FanoutPlan:
    """Everything needed to run a fan-out — assembled before the first
    shard dispatch so callers can decide to run the body inline (the
    ``run_snapshot`` path) or spawn it as a background task (the
    single-node dispatch path)."""

    parent_job: Job
    parent_ws: str
    element_ids: list[str]
    arrayed_input_ports: list[str]
    pack_outputs: dict[str, dict[str, Any]]
    input_handles: dict[str, str]
    session_node_id: str
    input_paths_by_port: dict[str, list[str]]
    workspace_root_override: str | None = None


def _mapped_union_branch(
    graph: WorkflowGraph, catalog, node: GraphNode, port: str, handle: Handle
) -> int:
    from hololab.gateway.array_assemble import port_view
    from hololab.gateway.port_type_ir import ArrayType, UnionType, mapped_union_matches
    from hololab.gateway.workflows import resolved_port_types, tags_compatible

    edges = [e for e in graph.edges if e.target == node.id and e.targetHandle == port]
    if len(edges) != 1:
        raise WorkflowRunError(f"mapped union {port!r} requires one typed upstream edge")
    edge = edges[0]
    nodes = {n.id: n for n in graph.nodes}
    upstream = nodes[edge.source]
    packs = packs_by_key_from_catalog(catalog)
    source_pack, target_pack = port_view(upstream, packs), port_view(node, packs)
    if source_pack is None or target_pack is None:
        raise WorkflowRunError(f"mapped union {port!r} requires frozen port declarations")
    source_types, _ = resolved_port_types(upstream, source_pack, graph, nodes, packs)
    target_types, _ = resolved_port_types(node, target_pack, graph, nodes, packs)
    source = source_types.outputs[edge.sourceHandle].views.aggregate
    target = target_types.inputs[port].views.aggregate
    if not isinstance(target, ArrayType) or not isinstance(target.element, UnionType):
        raise WorkflowRunError(f"mapped union {port!r} has inconsistent frozen port declarations")
    matches = mapped_union_matches(
        source,
        target,
        tags_compatible,
        require_axis_label_match=target_pack.inputs[port].require_axis_label_match,
    )
    if len(matches) != 1:
        reason = "ambiguous branches" if matches else "no matching branch"
        raise WorkflowRunError(f"mapped union {port!r}: {reason}")
    # Runtime tags can narrow a source declaration, but cannot silently select
    # a different invocation. The frozen graph remains the authority on axes.
    leaf = target.element.variants[matches[0]]
    while isinstance(leaf, ArrayType):
        leaf = leaf.element
    if not handle.tags or "any" in handle.tags or not tags_compatible(handle.tags, leaf.tags):
        raise WorkflowRunError(f"mapped union {port!r}: artifact tags contradict the frozen branch")
    return matches[0]


def _validate_mapped_union_paths(paths: list[str], variant: dict, port: str) -> None:
    from hololab.manifest.data_contract import ContractError, validate_path
    from hololab.manifest.schema import PortTypeVariant

    spec = PortTypeVariant.model_validate(variant)
    if not paths:
        raise WorkflowRunError(f"mapped union {port!r} has an empty outer array")
    for index, path in enumerate(paths):
        try:
            if spec.arrayed and not enumerate_array_entries(path):
                raise ContractError(f"input.{port}[{index}]: empty invocation array")
            validate_path(Path(path), spec, label=f"input.{port}[{index}]")
        except (ValueError, OSError) as exc:
            raise WorkflowRunError(str(exc)) from exc


async def _prepare_fanout(
    app: FastAPI,
    *,
    snapshot_id: str,
    workflow_id: str,
    gnode: GraphNode,
    pack_entry: dict[str, Any],
    input_handles: dict[str, str],
    graph: WorkflowGraph | None = None,
) -> _FanoutPlan:
    """Validate + create the parent-job row. Returns as soon as the row
    is written (before any shard dispatch), so a fire-and-forget caller
    can hand the parent_job_id back to the client.
    """

    registry: NodeRegistry = app.state.registry
    store: JobsStore = app.state.jobs_store
    handles: HandleBook = app.state.handles
    hub: FrontendHub = app.state.hub

    assert gnode.assigned_node_id is not None
    session = registry.get_session(gnode.assigned_node_id)
    if session is None:
        raise WorkflowRunError(
            f"assigned compute node {gnode.assigned_node_id!r} is no longer connected"
        )
    from hololab.gateway.artifact_roots import resolve_job_workspace_root

    try:
        effective_ws, ws_override = await resolve_job_workspace_root(
            app.state.db, workflow_id, session
        )
    except ValueError as exc:
        raise WorkflowRunError(str(exc)) from exc
    if effective_ws is None:
        raise WorkflowRunError(
            f"compute node {gnode.assigned_node_id!r} has no known workspace_root — "
            "cannot compute shard output prefix for fan-out"
        )

    pack_inputs: dict[str, dict[str, Any]] = pack_entry.get("inputs", {})
    pack_outputs: dict[str, dict[str, Any]] = pack_entry.get("outputs", {})

    arrayed_input_ports = [
        port
        for port, spec in pack_inputs.items()
        if not spec.get("scalar", False) and port in input_handles
    ]
    if not arrayed_input_ports:
        raise WorkflowRunError(
            f"graph node {gnode.id!r} has arrayed_toggle on but its pack "
            f"declares no arrayed inputs — nothing to fan out over"
        )

    effective_params = dict(gnode.params)

    # Fan-out removes exactly one outer collection; the manifest describes
    # what remains for one algorithm invocation.
    selected_branches = {}
    for port in arrayed_input_ports:
        variants = pack_inputs[port].get("any_of") or []
        if not variants:
            continue
        if graph is None:
            raise WorkflowRunError(f"mapped union {port!r} requires a frozen graph")
        catalog = (
            (graph.execution or {}).get("packs", []) if graph.execution else registry.catalog_json()
        )
        handle = await handles.get(input_handles[port])
        if handle is None:
            raise WorkflowRunError(f"mapped union {port!r} has no registered artifact")
        branch = _mapped_union_branch(graph, catalog, gnode, port, handle)
        selected_branches[port] = branch
    port_depths = {
        port: _arrayed_port_depth(port, pack_inputs[port], effective_params)
        for port in arrayed_input_ports
    }
    input_paths_by_port = await _discover_arrayed_paths(
        handles=handles,
        input_handles=input_handles,
        arrayed_input_ports=arrayed_input_ports,
        port_depths=port_depths,
    )
    for port, branch in selected_branches.items():
        await asyncio.to_thread(
            _validate_mapped_union_paths,
            input_paths_by_port[port],
            pack_inputs[port]["any_of"][branch],
            port,
        )
    element_ids = [encode_position(i) for i in range(len(next(iter(input_paths_by_port.values()))))]

    parent_job = Job(
        job_id=str(uuid.uuid4()),
        workflow_id=workflow_id,
        snapshot_id=snapshot_id,
        algorithm_name=gnode.algorithm_name,
        algorithm_version=gnode.algorithm_version,
        params=effective_params,
        input_handles=input_handles,
        graph_node_id=gnode.id,
        state=JobState.PENDING,
        node_id=session.node_id,
        # Planned shard count — frozen at the moment fan-out begins so the
        # frontend's progress denominator is the plan, not the lazily-
        # created row-count that grows as shards are dispatched.
        expected_shards=len(element_ids),
    )
    await store.create(parent_job)
    if selected_branches:
        await store.record_event(parent_job.job_id, "fanout:input_branches", selected_branches)
    await store.set_code_identity(parent_job.job_id, gnode.code_identity)
    # Attribute at parent-job CREATION, not after the fan-out completes.
    # A downstream ``dispatch_graph_node`` that runs while shards are in
    # flight looks the parent up via ``snapshot_jobs.get_job_at`` and
    # inspects its ``state``; without an early attribution the slot
    # reads as "no produced artifact; run it first" mid-fan-out, which
    # is misleading (2026-09-22 report). ``_resolve_inputs_from_snapshot``
    # now branches on the attributed job's state:
    #   * DONE           → wire the handles
    #   * PENDING/ASSIGNED/RUNNING → "still running (X/Y shards)"
    #   * FAILED/CANCELLED         → "last attempt failed; re-run"
    # Continue-vs-Fork detection (see the ``if base_snapshot_id`` block
    # in ``dispatch_graph_node``) treats FAILED/CANCELLED as slot-empty
    # so a re-run of a failed slot stays a Continue, not a Fork.
    snapshot_jobs_store: SnapshotJobsStore = app.state.snapshot_jobs
    await snapshot_jobs_store.attribute(snapshot_id, parent_job.job_id, gnode.id)
    _push_update(hub, parent_job)

    parent_ws = str(Path(effective_ws) / "w" / workflow_id / "j" / parent_job.job_id)
    log.info(
        "fanout begin",
        parent_job_id=parent_job.job_id,
        graph_node=gnode.id,
        pack=f"{gnode.algorithm_name}@{gnode.algorithm_version}",
        element_count=len(element_ids),
        compute_node=session.node_id,
    )
    return _FanoutPlan(
        parent_job=parent_job,
        parent_ws=parent_ws,
        element_ids=element_ids,
        arrayed_input_ports=arrayed_input_ports,
        pack_outputs=pack_outputs,
        input_handles=input_handles,
        session_node_id=session.node_id,
        input_paths_by_port=input_paths_by_port,
        workspace_root_override=ws_override,
    )


async def _execute_fanout_body(
    app: FastAPI,
    *,
    snapshot_id: str,
    workflow_id: str,
    gnode: GraphNode,
    plan: _FanoutPlan,
    job_timeout_s: float,
) -> dict[str, str]:
    """Run the shard pool for a prepared fan-out. Returns
    ``{port -> aggregate_handle_id}``. Transitions the parent job
    PENDING → ASSIGNED → RUNNING → DONE|FAILED. Raises
    :class:`WorkflowRunError` on any shard failure — after every shard has
    reached a terminal state, so a stragglers-still-running node cannot
    leak past the raise.

    Two phases:

    1. **Row creation** — every shard's ``jobs`` row is written in
       ``PENDING`` upfront (matches ``expected_shards`` semantics, gives
       the snapshot detail endpoint / RecentJobsPanel the full row set
       from the first frame). No ``JobAssign`` frames are sent yet.
    2. **Bounded dispatch** — an ``asyncio.Semaphore(parallelism)`` gates
       how many shards are ASSIGNED + in flight at once. All shards run
       through :func:`asyncio.gather` with ``return_exceptions=True`` so
       one failure does NOT short-circuit the pool (fail-fast v2 concern);
       the parent is marked FAILED once after every shard is terminal.
    """

    registry: NodeRegistry = app.state.registry
    store: JobsStore = app.state.jobs_store
    handles: HandleBook = app.state.handles
    hub: FrontendHub = app.state.hub

    parent_assigned = JobStateMachine.transition(
        plan.parent_job, JobState.ASSIGNED, node_id=plan.session_node_id
    )
    _, payload = event_from_transition(plan.parent_job, parent_assigned)
    await store.update(parent_assigned, "transition:assigned", payload)
    _push_update(hub, parent_assigned)
    parent_running = JobStateMachine.transition(parent_assigned, JobState.RUNNING)
    _, payload = event_from_transition(parent_assigned, parent_running)
    await store.update(parent_running, "transition:running", payload)
    _push_update(hub, parent_running)

    # -- Phase 1: create every shard row upfront in PENDING ------------------
    #
    # Serial (~48 s on 100-shard merge fan-out): 3 handle reads + 3 handle
    # writes + 1 job write + 1 event write per shard, each ``Database.write``
    # trip its own transaction. That's ~800 fsyncs interleaved with unrelated
    # writer-queue traffic. Batched (below): O(1) parent-handle reads +
    # one ``register_many`` for every sub-handle + one ``create_many`` for
    # every shard row. Two transactions total instead of hundreds.
    shards: list[tuple[int, list[str], Job, list[dict[str, str]]]] = await _prepare_shard_rows(
        store=store,
        handles=handles,
        plan=plan,
        snapshot_id=snapshot_id,
        workflow_id=workflow_id,
        gnode=gnode,
    )
    # Non-blocking WS broadcast for every freshly-minted PENDING row.
    # Each ``_push_update`` is a per-subscriber ``queue.put_nowait`` — the
    # actual send happens on the subscriber's pump task, so this loop is
    # a tight in-memory hot path, not another DB round-trip storm.
    for _idx, _eids, shard, _paths in shards:
        _push_update(hub, shard)

    # -- Phase 2: bounded-concurrent dispatch --------------------------------
    parallelism = max(1, int(getattr(gnode, "parallelism", 1) or 1))
    sem = asyncio.Semaphore(parallelism)

    async def _run_one(
        idx: int,
        batch_element_ids: list[str],
        shard: Job,
        batch_input_paths: list[dict[str, str]],
    ) -> tuple[int, str, Job]:
        # ``element_id`` in the return tuple is the batch's LEAD element
        # (first item). Kept as a single string for backward-compat with
        # every error / logging call site that formats "element {eid}
        # failed"; batched shards that fail already carry the full list
        # in the row's ``shard_element_ids`` for anyone who needs the
        # rest.
        element_id = batch_element_ids[0]
        async with sem:
            # Between phase 1 (shard created PENDING) and now, the parent
            # or this shard may have been cancelled by an API call. Read
            # both back from the DB before dispatching — otherwise a
            # stale in-memory ``shard`` (still PENDING) would drive a
            # PENDING→ASSIGNED transition that overwrites the CANCELLED
            # state the cancel API just wrote. That was the "cancel-all
            # doesn't stop the loop, new colmap keeps spawning" bug.
            shard_now = await store.get(shard.job_id)
            if shard_now is None:
                # Read-after-write race: phase-1 ``create_many`` committed on
                # the writer connection but the reader connection's snapshot
                # has not yet caught up. Observed in prod as a 100-shard tri
                # fan-out stranding its first ``parallelism`` shards in
                # PENDING (the ones that acquired the semaphore microseconds
                # after commit — subsequent ones read successfully). The
                # only other code path that DELETEs from ``jobs`` is
                # ``snapshot_delete``, which cannot fire mid-fanout (the
                # parent is still alive), so a ``None`` here means "our own
                # write, reader hasn't seen it yet" — not "row genuinely
                # gone". Trust the in-memory shard we just wrote and
                # proceed rather than fast-returning PENDING (which the
                # aggregator turns into "shard N finished pending" and
                # fails the whole parent — the exact 2026-09-26 incident).
                shard_now = shard
            if shard_now.state != JobState.PENDING:
                # Cascade already flipped this row (or somebody cancelled
                # this shard directly). Do not dispatch.
                return (idx, element_id, shard_now)
            parent_now = await store.get(plan.parent_job.job_id)
            if parent_now is not None and parent_now.state == JobState.CANCELLED:
                # Parent was cancelled during dispatch. Flip this pending
                # shard to CANCELLED so downstream aggregation and the
                # snapshot detail endpoint see a coherent terminal state
                # rather than a permanent PENDING row.
                if JobStateMachine.can_transition(shard_now.state, JobState.CANCELLED):
                    cancelled = JobStateMachine.transition(
                        shard_now,
                        JobState.CANCELLED,
                        fail_reason=JobFailReason.CANCELLED,
                    )
                    _, payload = event_from_transition(shard_now, cancelled)
                    await store.update(cancelled, "transition:cancelled", payload)
                    _push_update(hub, cancelled)
                    return (idx, element_id, cancelled)
                return (idx, element_id, shard_now)
            try:
                await _dispatch_prepared_shard(
                    registry=registry,
                    store=store,
                    hub=hub,
                    gnode=gnode,
                    shard=shard_now,
                    shard_element_id=element_id,
                    shard_output_prefix=plan.parent_ws,
                    shard_input_paths=batch_input_paths[0] if len(batch_element_ids) == 1 else {},
                    batch_element_ids=batch_element_ids,
                    batch_input_paths=batch_input_paths,
                    workspace_root=plan.workspace_root_override,
                )
            except Exception as exc:
                # Log before re-raising into ``gather(return_exceptions=True)``
                # so the failure isn't silently swallowed. The aggregator
                # still records this shard as ``shard raised: ...`` in the
                # parent's fail_message; this log makes triage easy without
                # crawling the parent row.
                log.warning(
                    "fanout shard dispatch failed",
                    parent_job_id=plan.parent_job.job_id,
                    shard_job_id=shard.job_id,
                    element_id=element_id,
                    error=str(exc),
                    sqlite_errorcode=getattr(exc, "sqlite_errorcode", None),
                    sqlite_errorname=getattr(exc, "sqlite_errorname", None),
                    exc_info=True,
                )
                # If the shard never made it past PENDING (e.g. session was
                # gone by the time ``_dispatch_prepared_shard`` looked it
                # up), flip it here. Otherwise the row stays ``pending``
                # forever: the mid-flight orphan sweep only covers
                # ``assigned``/``running`` (see
                # ``registry.mark_stuck_jobs_orphaned_for_node``), and the
                # fanout aggregator's ``_mark_parent_failed`` never touches
                # shard rows. Shards that failed AFTER the ASSIGNED
                # transition are already handled inside
                # ``_dispatch_prepared_shard`` via ``_fail_after_send_error``.
                current = await store.get(shard.job_id)
                if current is not None and current.state is JobState.PENDING:
                    failed = JobStateMachine.transition(
                        current,
                        JobState.FAILED,
                        fail_reason=JobFailReason.SYSTEM_ERROR,
                        fail_message=f"dispatch failed: {exc!r}",
                    )
                    _, payload = event_from_transition(current, failed)
                    await store.update(failed, "transition:failed", payload)
                    _push_update(hub, failed)
                raise
            final = await _await_job_terminal(store, shard.job_id, timeout_s=job_timeout_s)
            return (idx, element_id, final)

    log.info(
        "fanout dispatch pool",
        parent_job_id=plan.parent_job.job_id,
        graph_node=gnode.id,
        shard_count=len(shards),
        parallelism=parallelism,
    )
    results = await asyncio.gather(
        *(_run_one(i, eids, s, paths) for (i, eids, s, paths) in shards),
        return_exceptions=True,
    )

    # If the parent was cancelled by an API call while dispatch was in
    # flight, the parent row is already CANCELLED in the DB. Do NOT try
    # to flip it to DONE or FAILED — that would (a) illegally re-open a
    # terminal state or (b) overwrite the operator's cancel decision.
    # Still raise so ``run_snapshot`` halts downstream nodes rather than
    # feeding them a partial aggregate.
    parent_check = await store.get(plan.parent_job.job_id)
    if parent_check is not None and parent_check.state is JobState.CANCELLED:
        raise WorkflowRunError(f"fanout for graph node {gnode.id!r}: cancelled by operator")

    # Collect every failure before marking the parent — we do not fail-fast
    # (v1 semantics per product spec). Truncate the reason to keep the DB
    # column bounded when a very wide fan-out fails wholesale.
    # ``CANCELLED`` shards from an operator cancel are not counted as
    # shard-authored failures; the parent-check above short-circuits that
    # case, so any remaining CANCELLED here means a per-shard cancel that
    # the operator wanted logged rather than eaten.
    failures: list[str] = []
    shard_fail_reasons: list[JobFailReason] = []
    for r in results:
        if isinstance(r, BaseException):
            failures.append(f"shard raised: {r!r}")
            shard_fail_reasons.append(JobFailReason.SYSTEM_ERROR)
            continue
        idx, element_id, final = r
        if final.state is not JobState.DONE:
            msg = f"shard {idx} (element {element_id!r}) finished {final.state.value}"
            if final.fail_message:
                msg += f": {final.fail_message}"
            failures.append(msg)
            if final.fail_reason is not None:
                shard_fail_reasons.append(final.fail_reason)
    if failures:
        reason = "; ".join(failures[:5])
        if len(failures) > 5:
            reason += f"; +{len(failures) - 5} more"
        # Preserve infra-class classification on the parent when every
        # shard-authored failure was transport-class (gateway unreachable,
        # peer 5xx, node crash). Mixed or user-authored failures fall back
        # to USER_ERROR — the default aggregate reason. This keeps a
        # briefly-starved gateway from painting a whole fan-out as
        # "user error" in the run history + retry policy.
        parent_reason = _aggregate_parent_fail_reason(shard_fail_reasons)
        await _mark_parent_failed(
            store, hub, parent_running, reason=reason, fail_reason=parent_reason
        )
        raise WorkflowRunError(f"fanout for graph node {gnode.id!r}: {reason}")

    # Resolve ``tags_from`` for the aggregate handles the same way
    # ``handle_register`` does for scalar outputs — otherwise a generic
    # utility pack's arrayed aggregate (e.g. ``regroup.out``) lands in
    # the handle book as ``["any"]`` and hides its runtime class from
    # tag-driven consumers. One catalog snapshot is enough for all ports.
    catalog_json = registry.catalog_json()
    packs_by_key = packs_by_key_from_catalog(catalog_json)

    parent_outputs: dict[str, str] = {}
    for port_name, spec in plan.pack_outputs.items():
        aggregate_path = str(Path(plan.parent_ws) / port_name)
        try:
            size_bytes = _dir_size_bytes(Path(aggregate_path))
        except OSError:
            size_bytes = None
        resolved_tags = await resolve_handle_output_tags(
            app.state.workflows,
            packs_by_key,
            snapshot_id=snapshot_id,
            workflow_id=workflow_id,
            graph_node_id=gnode.id,
            port_name=port_name,
            raw_tags=list(spec.get("tags", [])),
        )
        aggregate = Handle(
            handle_id=str(uuid.uuid4()),
            node_id=plan.session_node_id,
            storage="dir",
            tags=resolved_tags,
            path=aggregate_path,
            size_bytes=size_bytes,
            job_id=plan.parent_job.job_id,
            output_port_name=port_name,
        )
        await handles.register(aggregate)
        parent_outputs[port_name] = aggregate.handle_id

    parent_done = JobStateMachine.transition(parent_running, JobState.DONE)
    _, payload = event_from_transition(parent_running, parent_done)
    await store.update(parent_done, "transition:done", payload)
    _push_update(hub, parent_done)
    for child in await store.terminalize_pending_children_of_terminal_parents([parent_done.job_id]):
        _push_update(hub, child)
    log.info(
        "fanout done",
        parent_job_id=plan.parent_job.job_id,
        graph_node=gnode.id,
        element_count=len(plan.element_ids),
    )
    return parent_outputs


async def _prepare_shard_rows(
    *,
    store: JobsStore,
    handles: HandleBook,
    plan: _FanoutPlan,
    snapshot_id: str,
    workflow_id: str,
    gnode: GraphNode,
) -> list[tuple[int, list[str], Job, list[dict[str, str]]]]:
    """Materialise every shard's ``jobs`` row + synthetic sub-handles in-memory,
    then flush them to SQLite in two batched transactions.

    Each port selects its own path at the same list position. Encoded
    positions determine output slots independently of source names and batching.
    Sub-handles inherit the parent's
    tags / node_id and carry ``job_id=None`` exactly as before,
    and shard rows carry the same PENDING state + input_handles map + params.

    Why the split matters:

    * Old path: each shard triggered 3+ ``Database.write`` round-trips
      (1 read per arrayed input to fetch the parent handle, 1 write per
      arrayed input to register the sub-handle, plus 1 write for the
      shard row + its ``job_events`` "created" entry). For a 100-shard,
      3-arrayed-input fan-out that was ~700 writer-loop trips, each its
      own transaction + fsync. Because the writer coroutine interleaves
      with unrelated gateway work, the observed phase-1 wall was ~48 s.
    * New path: read each parent handle **once** (K reads for K arrayed
      ports, not K x N), then ``register_many`` all N x K sub-handles in
      one transaction and ``create_many`` all N shard rows in another.
      Two commits instead of ~700; the observed wall drops to <500 ms.

    Broadcast is deliberately NOT batched here — the caller emits
    per-shard ``job_update`` frames in a tight non-blocking loop after
    this function returns, so the frontend's wire contract (one frame
    per shard, in the order shards were created) stays intact.
    """

    if plan.element_ids != [encode_position(i) for i in range(len(plan.element_ids))]:
        raise WorkflowRunError("fan-out plan must contain consecutive encoded positions")
    if set(plan.input_paths_by_port) != set(plan.arrayed_input_ports) or any(
        len(paths) != len(plan.element_ids) for paths in plan.input_paths_by_port.values()
    ):
        raise WorkflowRunError("fan-out plan paths must align with every mapped position")
    if not plan.element_ids:
        return []

    # 1) One read per arrayed input port. The scalar (non-arrayed) input
    #    handles pass through unchanged and never need a lookup here.
    parent_by_port: dict[str, Handle] = {}
    for port in plan.arrayed_input_ports:
        parent_handle_id = plan.input_handles[port]
        parent = await handles.get(parent_handle_id)
        if parent is None:
            raise WorkflowRunError(
                f"arrayed input handle {parent_handle_id!r} for port {port!r} not registered"
            )
        parent_by_port[port] = parent

    # 2) Build every sub-handle + shard Job in memory, no DB writes yet.
    #
    # Also stash the concrete local path for every arrayed sub-handle in
    # ``shard_input_paths`` — the gateway already knows the answer
    # (``plan.input_paths_by_port[port][position]``), and passing it inline on the
    # ``JobAssign`` frame lets the node skip a per-shard
    # ``handle_locate`` round-trip against the gateway. See
    # ``JobAssign.input_paths`` in ``protocol/messages.py``.
    #
    # One outer element is always one shard. Legacy GraphNode.batch_size
    # is accepted on input only and must never change dispatch granularity.
    sub_handles: list[Handle] = []
    shard_rows: list[Job] = []
    shards: list[tuple[int, list[str], Job, list[dict[str, str]]]] = []
    now = time.time()
    element_ids = plan.element_ids

    for idx, element_id in enumerate(element_ids):
        batch = [element_id]
        batch_input_paths: list[dict[str, str]] = []
        # Non-arrayed inputs are the same for every element in the batch
        # (scalar upstream). Arrayed inputs differ per element — one
        # synthetic sub-handle per (element, arrayed_port).
        shard_inputs: dict[str, str] = {
            port: handle_id
            for port, handle_id in plan.input_handles.items()
            if port not in plan.arrayed_input_ports
        }
        for element_id in batch:
            elem_paths: dict[str, str] = {}
            for port in plan.arrayed_input_ports:
                parent = parent_by_port[port]
                sub_path = plan.input_paths_by_port[port][decode_position(element_id)]
                sub = Handle(
                    handle_id=str(uuid.uuid4()),
                    node_id=plan.session_node_id,
                    storage="file" if Path(sub_path).is_file() else "dir",
                    tags=list(parent.tags),
                    path=sub_path,
                    size_bytes=None,
                    job_id=None,
                    output_port_name=None,
                    created_ts=now,
                )
                sub_handles.append(sub)
                # For the DB ``input_handles`` map on the shard row we
                # keep the FIRST element's sub-handle id per port —
                # legacy consumers (rerun-from, artifact lookup) that
                # inspect ``shard.input_handles`` still resolve. The
                # per-element ids live on the sub_handles list; node
                # uses ``shard_input_paths`` (not handle_id lookup) for
                # every batched element.
                shard_inputs.setdefault(port, sub.handle_id)
                elem_paths[port] = sub_path
            batch_input_paths.append(elem_paths)

        # Single-element batches use the scalar encoded position; larger
        # batches carry their consecutive encoded positions as a list.
        shard = Job(
            job_id=str(uuid.uuid4()),
            workflow_id=workflow_id,
            snapshot_id=snapshot_id,
            algorithm_name=gnode.algorithm_name,
            algorithm_version=gnode.algorithm_version,
            params=dict(plan.parent_job.params),
            input_handles=shard_inputs,
            graph_node_id=gnode.id,
            parent_job_id=plan.parent_job.job_id,
            shard_element_id=batch[0],
            shard_element_ids=None,
            created_ts=now,
            updated_ts=now,
        )
        shard_rows.append(shard)
        shards.append((idx, list(batch), shard, batch_input_paths))

    # 3) Two flushes. Handles first so that when a peer reader observes
    #    a shard's input_handles map, every referenced handle_id already
    #    resolves — the visibility rule matches the pre-refactor order
    #    ("register then create-row").
    await handles.register_many(sub_handles)
    await store.create_many(shard_rows)
    return shards


async def _run_fanout_node(
    app: FastAPI,
    *,
    snapshot_id: str,
    workflow_id: str,
    gnode: GraphNode,
    pack_entry: dict[str, Any],
    input_handles: dict[str, str],
    job_timeout_s: float,
    graph: WorkflowGraph | None = None,
    on_job=None,
) -> tuple[str, dict[str, str]]:
    """Blocking fan-out — used by :func:`run_snapshot` where the caller
    waits for every shard to finish before proceeding to the next node.

    See :func:`_prepare_fanout` + :func:`_execute_fanout_body` for the
    split used by the single-node dispatch path.
    """

    plan = await _prepare_fanout(
        app,
        snapshot_id=snapshot_id,
        workflow_id=workflow_id,
        gnode=gnode,
        pack_entry=pack_entry,
        input_handles=input_handles,
        graph=graph,
    )
    if on_job is not None:
        on_job(plan.parent_job.job_id)
    outputs = await _execute_fanout_body(
        app,
        snapshot_id=snapshot_id,
        workflow_id=workflow_id,
        gnode=gnode,
        plan=plan,
        job_timeout_s=job_timeout_s,
    )
    return plan.parent_job.job_id, outputs


def enumerate_arrayed_elements(path: str, *, port: str) -> list[str]:
    """Return one layer's storage basenames in complete-basename byte order.

    These names locate values within this container; they are not element IDs.
    """
    try:
        return [entry.name for entry in enumerate_array_entries(path)]
    except (OSError, ValueError) as exc:
        raise WorkflowRunError(f"cannot list arrayed input {port!r} ({path}): {exc}") from exc


def _arrayed_port_depth(port: str, spec: dict[str, Any], effective_params: dict[str, Any]) -> int:
    """Fan-out enumerates its one added outer collection, not invocation axes."""
    from hololab.gateway.port_type_ir import enumeration_depth

    try:
        return enumeration_depth(port, spec, effective_params)
    except ValueError as exc:
        raise WorkflowRunError(str(exc)) from exc


async def _discover_arrayed_paths(
    *,
    handles: HandleBook,
    input_handles: dict[str, str],
    arrayed_input_ports: list[str],
    port_depths: dict[str, int] | None = None,
) -> dict[str, list[str]]:
    """Snapshot each mapped port independently and zip equal outer lengths.

    Broadcast ports are absent from ``arrayed_input_ports``. Only one outer
    layer is consumed, even when an invocation receives a nested collection.
    """
    if not arrayed_input_ports:
        raise WorkflowRunError("fan-out requires at least one mapped input")
    if port_depths is not None and any(port_depths.get(p, 1) != 1 for p in arrayed_input_ports):
        raise WorkflowRunError("fan-out enumeration depth must be exactly one outer layer")
    paths_by_port: dict[str, list[str]] = {}
    for port in arrayed_input_ports:
        handle_id = input_handles.get(port)
        if handle_id is None:
            raise WorkflowRunError(
                f"arrayed input {port!r} is not wired — cannot enumerate positions"
            )
        handle = await handles.get(handle_id)
        if handle is None:
            raise WorkflowRunError(
                f"arrayed input handle {handle_id!r} for port {port!r} is not registered"
            )
        names = enumerate_arrayed_elements(handle.path, port=port)
        paths_by_port[port] = [str(Path(handle.path) / name) for name in names]
    if len({len(paths) for paths in paths_by_port.values()}) != 1:
        counts = "; ".join(
            f"{port!r} has {len(paths)} element(s)" for port, paths in paths_by_port.items()
        )
        raise WorkflowRunError(f"arrayed inputs disagree on outer length: {counts}")
    return paths_by_port


async def _shard_input_handles(
    *,
    handles: HandleBook,
    input_handles: dict[str, str],
    arrayed_input_ports: list[str],
    element_id: str,
    producer_node_id: str,
    input_paths_by_port: dict[str, list[str]],
) -> dict[str, str]:
    """Build one shard's ``input_handles`` map.

    For each arrayed input port we register a *synthetic sub-handle* whose
    path is that port's independently enumerated value at the decoded position. Same-node
    handle_locate short-circuits to the local path, so no cross-node
    transport is needed. Non-arrayed inputs are passed through unchanged.

    The synthetic handle rows are transient bookkeeping — they inherit tags from the parent; storage reflects the selected leaf. They are not registered against any
    job (``job_id`` NULL) so they don't pollute per-job artifact accounting.
    """

    position = decode_position(element_id)
    shard_inputs: dict[str, str] = {}
    for port, handle_id in input_handles.items():
        if port not in arrayed_input_ports:
            shard_inputs[port] = handle_id
            continue
        parent_handle = await handles.get(handle_id)
        if parent_handle is None:
            raise WorkflowRunError(
                f"arrayed input handle {handle_id!r} for port {port!r} not registered"
            )
        sub_path = input_paths_by_port[port][position]
        sub_handle = Handle(
            handle_id=str(uuid.uuid4()),
            node_id=producer_node_id,
            storage="file" if Path(sub_path).is_file() else "dir",
            tags=list(parent_handle.tags),
            path=sub_path,
            size_bytes=None,
            job_id=None,
            output_port_name=None,
        )
        await handles.register(sub_handle)
        shard_inputs[port] = sub_handle.handle_id
    return shard_inputs


async def _create_shard_row(
    *,
    store: JobsStore,
    hub: FrontendHub,
    snapshot_id: str,
    workflow_id: str,
    gnode: GraphNode,
    parent_job_id: str,
    shard_element_id: str,
    shard_input_handles: dict[str, str],
    params: dict[str, Any],
) -> Job:
    """Create one shard job row in ``PENDING``. No transition, no send.

    Split out from :func:`_dispatch_prepared_shard` so a bounded-concurrent
    fan-out can materialise every shard row upfront (giving the snapshot
    detail endpoint / RecentJobsPanel the full row set from t=0) and then
    stagger the ASSIGNED transitions through a semaphore.

    ``params`` is the parent job's already-merged effective params — see
    the preparation resolver. Passed explicitly so every shard
    inherits the same rendered params as its parent (bypasses the stale-
    workflow gap where ``gnode.params`` still lacks manifest defaults).
    """

    shard = Job(
        job_id=str(uuid.uuid4()),
        workflow_id=workflow_id,
        snapshot_id=snapshot_id,
        algorithm_name=gnode.algorithm_name,
        algorithm_version=gnode.algorithm_version,
        params=dict(params),
        input_handles=shard_input_handles,
        graph_node_id=gnode.id,
        parent_job_id=parent_job_id,
        shard_element_id=shard_element_id,
    )
    await store.create(shard)
    _push_update(hub, shard)
    return shard


async def _fail_after_send_error(
    *,
    store: JobsStore,
    hub: FrontendHub,
    job: Job,
    exc: BaseException,
    transition_tag: str,
) -> None:
    """Finalise a just-ASSIGNED row as FAILED when ``send_text`` blew up.

    Cleanup path for the dispatch helpers: the row was already written
    in ASSIGNED before we tried to hand the frame to the WS. When that
    send raises (dead socket, keepalive timeout, transient close), the
    node has not learned about the job — so we must not leave a row
    the node has no way to complete. Flip to FAILED with SYSTEM_ERROR
    (infra-class, propagates to the parent's aggregate reason via
    :func:`_aggregate_parent_fail_reason`) and broadcast the update.
    Any error inside this cleanup is logged and swallowed so it never
    masks the original send failure — the caller re-raises that.
    """

    try:
        failed = JobStateMachine.transition(
            job,
            JobState.FAILED,
            fail_reason=JobFailReason.SYSTEM_ERROR,
            fail_message=f"send failed: {exc!r}",
        )
        _, payload = event_from_transition(job, failed)
        await store.update(failed, transition_tag, payload)
        _push_update(hub, failed)
    except Exception as cleanup_exc:  # pragma: no cover — defensive
        log.warning(
            "dispatch send-failure cleanup failed",
            job_id=job.job_id,
            original_error=str(exc),
            cleanup_error=str(cleanup_exc),
        )


async def _dispatch_prepared_shard(
    *,
    registry: NodeRegistry,
    store: JobsStore,
    hub: FrontendHub,
    gnode: GraphNode,
    shard: Job,
    shard_element_id: str,
    shard_output_prefix: str,
    shard_input_paths: dict[str, str] | None = None,
    batch_element_ids: list[str] | None = None,
    batch_input_paths: list[dict[str, str]] | None = None,
    workspace_root: str | None = None,
) -> None:
    """Transition an already-created shard PENDING → ASSIGNED and send its
    :class:`JobAssign` frame to the compute node. The compute-node session
    is re-looked-up here (not passed in) so a session drop mid-fanout
    surfaces as a per-shard failure rather than a wholesale crash.

    ``shard_input_paths`` is an optional ``{port -> absolute_local_path}``
    map for inputs whose location the gateway already knows (arrayed
    sub-handles use each port's independently enumerated path at position i).
    Passed inline on the ``JobAssign`` frame so the node can skip the
    per-shard ``handle_locate`` round-trip for those ports. Ports omitted
    from this map fall through to the usual locate path on the node.

    Legacy wire compatibility: ``batch_element_ids`` + ``batch_input_paths``
    may describe old multi-element assignments. New runs always pass
    a single element and its input paths. For legacy callers these can hold
    the full ordered list of elements and their per-element input paths.
    Both list lengths must match. The node uses these to render the
    pack's shell once per element and chain them under one bash
    ``set -euo pipefail`` wrapper. Length-1 batches leave both empty
    (or None) — dispatch behaviour is byte-identical to pre-batching.
    """

    assert gnode.assigned_node_id is not None
    session = registry.get_session(gnode.assigned_node_id)
    if session is None:
        raise WorkflowRunError(
            f"assigned compute node {gnode.assigned_node_id!r} dropped mid-fanout"
        )

    wire_name, wire_version = offered_identity(
        session.packs, shard.algorithm_name, shard.algorithm_version
    )
    from hololab.gateway.capabilities import require_check_support

    require_check_support(session, gnode)
    if gnode.code_identity and not getattr(session, "content_identity", False):
        raise WorkflowRunError("Compute node must support recorded content identity")
    await store.set_code_identity(shard.job_id, gnode.code_identity)
    assigned = JobStateMachine.transition(shard, JobState.ASSIGNED, node_id=session.node_id)
    kind, payload = event_from_transition(shard, assigned)
    await store.update(assigned, kind, payload)
    _push_update(hub, assigned)

    # A batched shard is signalled by ``len(batch_element_ids) > 1``.
    # Under that path the ``JobAssign.input_paths`` scalar map is
    # meaningless (there is no single element) so we drop it — the
    # node reads ``shard_input_paths`` (the per-element list) instead.
    is_batched = bool(batch_element_ids) and len(batch_element_ids) > 1
    if is_batched:
        assert batch_input_paths is not None
        assert len(batch_input_paths) == len(batch_element_ids), (
            "batch_element_ids and batch_input_paths must be aligned"
        )

    assign_msg = JobAssign(
        code_identity=gnode.code_identity,
        job_id=assigned.job_id,
        workflow_id=assigned.workflow_id,
        algorithm_name=wire_name,
        algorithm_version=wire_version,
        params=assigned.params,
        input_handles=assigned.input_handles,
        graph_node_id=assigned.graph_node_id,
        shard_element_id=shard_element_id,
        shard_output_prefix=shard_output_prefix,
        workspace_root=workspace_root,
        input_paths=({} if is_batched else (dict(shard_input_paths) if shard_input_paths else {})),
        shard_element_ids=list(batch_element_ids) if is_batched else [],
        shard_input_paths=[dict(m) for m in batch_input_paths] if is_batched else [],
    )
    frame = encode("job_assign", assign_msg, v=session.protocol_v)
    try:
        async with session.send_lock:
            await session.ws.send_text(frame)
    except Exception as exc:
        # The state transition to ASSIGNED above already landed in the
        # DB; if we let this raise without cleanup the row would stay
        # ``assigned`` forever (the node never received the frame, so
        # it will never send a terminal ``job_done`` / ``job_fail`` for
        # it). Flip to FAILED with SYSTEM_ERROR so the fanout aggregator
        # counts it as an infra-class failure and the parent job can
        # reach a terminal state promptly instead of waiting for
        # ``job_timeout_s`` (~24 h) to fire.
        await _fail_after_send_error(
            store=store,
            hub=hub,
            job=assigned,
            exc=exc,
            transition_tag="transition:failed",
        )
        raise

    await store.record_event(assigned.job_id, "dispatch_sent", {"node_id": session.node_id})

    log.info(
        "shard dispatched",
        parent_job_id=shard.parent_job_id,
        shard_job_id=assigned.job_id,
        element_id=shard_element_id,
    )


async def _mark_parent_failed(
    store: JobsStore,
    hub: FrontendHub,
    parent_running: Job,
    *,
    reason: str,
    fail_reason: JobFailReason = JobFailReason.USER_ERROR,
) -> None:
    """Transition a parent job to FAILED when a shard fails."""

    parent_failed = JobStateMachine.transition(
        parent_running,
        JobState.FAILED,
        fail_reason=fail_reason,
        fail_message=reason,
    )
    _, payload = event_from_transition(parent_running, parent_failed)
    await store.update(parent_failed, "transition:failed", payload)
    _push_update(hub, parent_failed)
    for child in await store.terminalize_pending_children_of_terminal_parents(
        [parent_failed.job_id]
    ):
        _push_update(hub, child)


def _aggregate_parent_fail_reason(shard_reasons: list[JobFailReason]) -> JobFailReason:
    """Choose the parent's ``fail_reason`` from the shard-level reasons.

    Rule: if every observed shard failure was infrastructure-class
    (``SYSTEM_ERROR`` or ``OOM``), the parent inherits ``SYSTEM_ERROR``
    — the workflow itself wasn't wrong, the plumbing was. Any user- or
    algorithm-authored failure downgrades the aggregate to
    ``USER_ERROR`` (the historical default) so operators aren't misled
    into treating a real bad-input case as transient. An empty list
    (shouldn't happen — we only call this when ``failures`` is
    non-empty) also falls back to ``USER_ERROR``.
    """

    if not shard_reasons:
        return JobFailReason.USER_ERROR
    infra = {JobFailReason.SYSTEM_ERROR, JobFailReason.OOM}
    if all(r in infra for r in shard_reasons):
        return JobFailReason.SYSTEM_ERROR
    return JobFailReason.USER_ERROR


def _dir_size_bytes(path: Path) -> int | None:
    """Best-effort directory-size walker for the aggregate handle's registration."""

    if not path.exists():
        return None
    total = 0
    try:
        for root, _dirs, files in os.walk(path, followlinks=False):
            for name in files:
                with contextlib.suppress(OSError):
                    total += Path(root, name).stat().st_size
    except OSError:
        return None
    return total


async def _resolve_origin_job_id(store: JobsStore, job: dict) -> str:
    """Walk the ``reused_from_job_id`` chain and return the origin job id.

    Handle registrations live only on jobs that actually executed a shell
    — reused-row jobs (rerun-from bookkeeping) inherit outputs by
    pointing at the job they reused. When rerun-from consumes a snapshot
    whose upstream was ITSELF a rerun-from, the graph is::

        Snap3.reused_row -> Snap2.reused_row -> Snap1.executed_job

    Direct ``handles.list_by_job(Snap2.reused_row.job_id)`` returns
    nothing; we must walk to ``Snap1.executed_job.job_id``. New code
    flattens the chain on write (see the same-named helper in
    ``gateway.app``), but any historical rows built before that flatten
    could still be N hops deep, so we bounded-loop with a cap to avoid
    an infinite loop on pathological data.

    Fan-out safety: when the input row is a SHARD (``parent_job_id`` set),
    hop to its parent first. The parent owns the aggregate arrayed<T>
    handle downstream needs; a shard only owns its per-element slice.
    This heals corrupt snapshots that had only shard attributions in
    ``snapshot_jobs`` (from pre-fix rerun-from selections) — the caller
    then hands the parent's job_id to ``handles.list_by_job`` and gets
    the aggregate handle back.
    """

    parent_job_id = job.get("parent_job_id")
    if parent_job_id is not None:
        parent_row = await store.get(parent_job_id)
        if parent_row is not None:
            job = _job_to_dict_for_chain(parent_row)

    origin_id = job["job_id"]
    reused = job.get("reused_from_job_id")
    hops = 0
    while reused is not None and hops < 16:
        origin_id = reused
        parent = await store.get(reused)
        if parent is None:
            break
        parent_dict = _job_to_dict_for_chain(parent)
        reused = parent_dict.get("reused_from_job_id")
        hops += 1
    return origin_id


def _job_to_dict_for_chain(job: Any) -> dict:
    """Extract just the fields the chain walker needs, from either a
    ``Job`` dataclass or a plain dict (list_by_snapshot returns dicts,
    store.get returns the dataclass)."""

    if hasattr(job, "job_id"):
        return {
            "job_id": job.job_id,
            "reused_from_job_id": job.reused_from_job_id,
        }
    return {
        "job_id": job.get("job_id"),
        "reused_from_job_id": job.get("reused_from_job_id"),
    }


async def create_reused_job_row(
    *,
    store: JobsStore,
    hub: FrontendHub,
    snapshot_id: str,
    workflow_id: str,
    gnode: GraphNode,
    reused_from_job_id: str,
) -> str:
    """Insert a done Job row for a rerun-from reused upstream, no dispatch.

    Called by the rerun-from endpoint before spawning the background
    executor so the reused rows are visible in ``/api/snapshots/{id}``
    immediately after the POST returns. The row's outputs are inherited
    via ``reused_from_job_id`` (list_by_snapshot walks back to the
    original job's handles).
    """

    job = Job(
        job_id=str(uuid.uuid4()),
        workflow_id=workflow_id,
        snapshot_id=snapshot_id,
        algorithm_name=gnode.algorithm_name,
        algorithm_version=gnode.algorithm_version,
        params=dict(gnode.params),
        input_handles={},
        graph_node_id=gnode.id,
        state=JobState.DONE,
        reused_from_job_id=reused_from_job_id,
        node_id=gnode.assigned_node_id,
    )
    await store.create(job)
    await store.set_code_identity(job.job_id, await store.get_code_identity(reused_from_job_id))
    _push_update(hub, job)
    return job.job_id


def _wire_inputs(
    gnode: GraphNode,
    graph: WorkflowGraph,
    outputs_by_graph_node: dict[str, dict[str, str]],
    *,
    routing=None,
) -> dict[str, str]:
    """Build ``{input_port -> handle_id}`` for one node from its incoming edges."""
    from hololab.gateway.conditional import (
        is_unselected_if_input_edge,
        resolve_effective_source,
        resolve_graph_routing,
    )

    plan = routing if routing is not None else resolve_graph_routing(graph, use_frozen=True)
    node_by_id = {n.id: n for n in graph.nodes}
    wired: dict[str, str] = {}
    for edge in graph.edges:
        if edge.target != gnode.id or is_unselected_if_input_edge(
            graph, plan, edge, node_by_id=node_by_id
        ):
            continue
        resolved = resolve_effective_source(graph, plan, edge.source, edge.sourceHandle)
        if resolved is None:
            raise WorkflowRunError(
                f"internal: upstream {edge.source!r}.{edge.sourceHandle!r} did not resolve through portal/IF"
            )
        src_node_id, src_port = resolved
        upstream_outputs = outputs_by_graph_node.get(src_node_id)
        if upstream_outputs is None:
            raise WorkflowRunError(
                f"internal: upstream {src_node_id!r} finished without registered outputs"
            )
        handle_id = upstream_outputs.get(src_port)
        if handle_id is None:
            raise WorkflowRunError(f"upstream job produced no output for port {src_port!r}")
        wired[edge.targetHandle] = handle_id
    return wired


async def _dispatch_job(
    *,
    registry: NodeRegistry,
    store: JobsStore,
    hub: FrontendHub,
    snapshot_id: str,
    workflow_id: str,
    gnode: GraphNode,
    input_handles: dict[str, str],
    pack_entry: dict[str, Any] | None = None,
    snapshot_jobs: SnapshotJobsStore | None = None,
    db: Any | None = None,
) -> str:
    """Create + assign + send job_assign. Returns the newly minted job id.

    ``gnode.params`` is already frozen by preparation. ``pack_entry`` is
    retained for caller compatibility and never supplies parameter values.

    ``snapshot_jobs`` is required when the caller wants attribute-at-
    creation semantics (2026-09-22 refactor): the freshly-minted job's
    row is written to ``snapshot_jobs`` immediately after ``store.create``
    so a downstream dispatch on the same snapshot sees a filled slot
    even mid-run (previously attribution only landed on WS ``job_done``,
    which opened a race window that surfaced as "no produced artifact"
    to the operator). Callers that don't want attribution (ad-hoc jobs
    with ``snapshot_id=None``) omit it. See ``_prepare_fanout`` for the
    fan-out counterpart.
    """

    assert gnode.assigned_node_id is not None
    session = registry.get_session(gnode.assigned_node_id)
    if session is None:
        raise WorkflowRunError(
            f"assigned compute node {gnode.assigned_node_id!r} is no longer connected"
        )

    if gnode.kind == "intrinsic" and gnode.operation not in session.intrinsics:
        raise WorkflowRunError("compute node must be upgraded to support array-assemble")

    logical_array = getattr(gnode, "logical_array", None)
    if logical_array:
        from hololab.gateway.logical_arrays import verify_execution_offer

        try:
            logical_array = verify_execution_offer(logical_array, session)
        except ValueError as exc:
            raise WorkflowRunError(str(exc)) from exc

    wire_name, wire_version = (
        (gnode.algorithm_name, gnode.algorithm_version)
        if gnode.kind == "intrinsic"
        else offered_identity(session.packs, gnode.algorithm_name, gnode.algorithm_version)
    )
    from hololab.gateway.capabilities import require_check_support

    require_check_support(session, gnode)
    if gnode.code_identity and not getattr(session, "content_identity", False):
        raise WorkflowRunError("Compute node must support recorded content identity")
    ws_override: str | None = None
    if db is not None:
        from hololab.gateway.artifact_roots import resolve_job_workspace_root

        try:
            _, ws_override = await resolve_job_workspace_root(db, workflow_id, session)
        except ValueError as exc:
            raise WorkflowRunError(str(exc)) from exc

    job = Job(
        job_id=str(uuid.uuid4()),
        workflow_id=workflow_id,
        snapshot_id=snapshot_id,
        algorithm_name=gnode.algorithm_name,
        algorithm_version=gnode.algorithm_version,
        params=dict(gnode.params),
        input_handles=input_handles,
        graph_node_id=gnode.id,
    )
    assigned = await store.create_assigned(
        job,
        node_id=session.node_id,
        code_identity=gnode.code_identity,
        attribute=snapshot_jobs is not None,
    )
    _push_update(hub, job)
    _push_update(hub, assigned)

    assign_msg = JobAssign(
        code_identity=gnode.code_identity,
        logical_array=logical_array,
        job_id=assigned.job_id,
        workflow_id=assigned.workflow_id,
        algorithm_name=wire_name,
        algorithm_version=wire_version,
        params=assigned.params,
        input_handles=assigned.input_handles,
        graph_node_id=assigned.graph_node_id,
        workspace_root=ws_override,
        intrinsic={"operation": gnode.operation, "assembly": gnode.assembly.model_dump()}
        if gnode.kind == "intrinsic"
        else None,
    )
    frame = encode("job_assign", assign_msg, v=session.protocol_v)
    try:
        async with session.send_lock:
            await session.ws.send_text(frame)
    except Exception as exc:
        # See the matching comment in ``_dispatch_prepared_shard`` — the
        # ASSIGNED row is already persisted; if send fails we must
        # finalise it here or the run loop's ``_await_job_terminal``
        # will block on a row the node never learned about.
        await _fail_after_send_error(
            store=store,
            hub=hub,
            job=assigned,
            exc=exc,
            transition_tag="transition:failed",
        )
        raise

    await store.record_event(assigned.job_id, "dispatch_sent", {"node_id": session.node_id})

    log.info(
        "dispatched",
        job_id=assigned.job_id,
        graph_node=gnode.id,
        pack=f"{gnode.algorithm_name}@{gnode.algorithm_version}",
        compute_node=session.node_id,
    )
    return assigned.job_id


async def _await_job_terminal(store: JobsStore, job_id: str, *, timeout_s: float) -> Job:
    """Block until the given job reaches done / failed / cancelled / interrupted.

    Delegates to :meth:`JobsStore.wait_terminal`, an in-process asyncio
    event-bus wired straight to :meth:`JobsStore.update`. The old
    500 ms poll loop was a comment away from this refactor for a
    while (see the historical note in ``execution.py`` git history);
    the event bus notifies waiters on the same tick the DB commit
    lands, cutting the per-shard tail latency to zero.

    ``INTERRUPTED`` is included because it's terminal per the state
    machine (``hololab.gateway.jobs`` — no outbound edges) — the
    landing state for a shard whose owning node reconnected but
    doesn't claim it anymore. ``ORPHANED`` is deliberately absent:
    the register-time reconciler can hoist it back to RUNNING, so
    treating it as terminal would drop still-alive work on the floor.
    Both selections are enforced by :meth:`JobsStore.wait_terminal`.
    """

    try:
        return await store.wait_terminal(job_id, timeout_s=timeout_s)
    except asyncio.TimeoutError as exc:
        raise WorkflowRunError(f"job {job_id} did not terminate within {timeout_s:.0f}s") from exc


async def _collect_output_handles(handles: HandleBook, job_id: str) -> dict[str, str]:
    """Return ``{output_port_name -> handle_id}`` for a completed job.

    The node stamps every registered handle with its declared output port
    name (``output_port_name`` in ``HandleRegister``). We just invert the
    list back into a port-name lookup.
    """

    registered = await handles.list_by_job(job_id)
    by_port: dict[str, str] = {}
    for h in registered:
        if h.output_port_name:
            by_port[h.output_port_name] = h.handle_id
    return by_port


# ---------------------------------------------------------------------------
# Internal helper (mirrors gateway.app._push_job_update to avoid the cycle).
# ---------------------------------------------------------------------------


def _push_update(hub: FrontendHub, job: Job) -> None:
    from hololab.gateway.app import _push_job_update

    _push_job_update(hub, job)


# ---------------------------------------------------------------------------
# Continue/Fork single-node dispatch (V8 model)
# ---------------------------------------------------------------------------
#
# The lineage-first snapshot model expresses two dispatch operations:
#
#   Continue(S, N) : N ∉ dom(S) → append a fresh job to S at N.
#                    Same snapshot_id. Inputs must all already be
#                    resolvable in S (i.e., every incoming edge points
#                    at a graph node already attributed to S).
#   Fork(S, N)     : N ∈ dom(S) → create a child snapshot S-prime,
#                    parent_snapshot_id = S. Inherit every attribution
#                    from S except the one at N and every attribution
#                    at a downstream-of-N graph node (per the current
#                    workflow graph — the user's editing state is the
#                    authoritative topology, matching Q3's "data-form
#                    over graph-form" rule).
#
# ``dispatch_graph_node`` implements both; the caller (the REST endpoint)
# just passes a base snapshot and a graph node id and discovers which
# operation was performed via the returned dict.


class DispatchError(RuntimeError):
    """Raised when a Continue/Fork dispatch can't be honoured.

    The endpoint layer converts this into a 400 with the message —
    unlike ``WorkflowRunError`` which is a run-loop assertion.
    """


async def dispatch_graph_node(
    app: FastAPI,
    *,
    workflow_id: str,
    graph: WorkflowGraph,
    graph_node_id: str,
    base_snapshot_id: str | None,
) -> dict[str, Any]:
    # Also protect internal callers that bypass the HTTP submission guard.
    # Gateway sessions and dispatch are owned by a single process/event loop.
    locks = getattr(app.state, "node_dispatch_locks", None)
    if locks is None:
        locks = app.state.node_dispatch_locks = {}
    queued_at = time.monotonic()
    async with locks.setdefault(workflow_id, asyncio.Lock()):
        return await _dispatch_graph_node(
            app,
            workflow_id=workflow_id,
            graph=graph,
            graph_node_id=graph_node_id,
            base_snapshot_id=base_snapshot_id,
            lock_wait_s=time.monotonic() - queued_at,
        )


async def _dispatch_graph_node(
    app: FastAPI,
    *,
    workflow_id: str,
    graph: WorkflowGraph,
    graph_node_id: str,
    base_snapshot_id: str | None,
    lock_wait_s: float = 0.0,
) -> dict[str, Any]:
    """Execute one graph node against a base snapshot (Continue or Fork).

    Args:
        app: the FastAPI app (for state access).
        workflow_id: the workflow to run under.
        graph: the current draft graph — used for edge topology and to
            look up the target node's algorithm/params/assignment.
        graph_node_id: id of the node to run.
        base_snapshot_id: base snapshot the dispatch extends or forks.
            When None, a fresh snapshot is created (Continue on an
            empty snapshot).

    Returns:
        ``{snapshot_id, job_id, operation, parent_snapshot_id?, forked_at?}``.

    Raises:
        DispatchError: if the target node's upstream inputs aren't
            resolvable in the base snapshot, or the assigned compute
            node is offline.
    """

    started = time.monotonic()
    spans: dict[str, float] = {}
    from hololab.gateway.workflows import WorkflowStore, downstream_closure

    snapshot_jobs: SnapshotJobsStore = app.state.snapshot_jobs
    workflows_store: WorkflowStore = app.state.workflows
    jobs_store: JobsStore = app.state.jobs_store
    hub: FrontendHub = app.state.hub
    registry: NodeRegistry = app.state.registry

    node_by_id = {n.id: n for n in graph.nodes}
    if graph_node_id not in node_by_id:
        raise DispatchError(f"graph node {graph_node_id!r} not in current graph")
    gnode = node_by_id[graph_node_id]
    from hololab.constants import is_conditional, is_constant, is_portal

    if is_constant(gnode):
        raise DispatchError("常量无需运行, 请运行消费节点")
    if is_conditional(gnode):
        raise DispatchError("IF 节点在调度前自动选路，无需单独运行")  # noqa: RUF001
    if is_portal(gnode):
        raise DispatchError("传送门节点仅负责透传连线，无需单独运行")  # noqa: RUF001
    if gnode.kind not in ("algorithm", "intrinsic"):
        raise DispatchError(
            f"graph node {graph_node_id!r} is a {gnode.kind} and cannot be dispatched"
        )

    from hololab.gateway.preparation import (
        changed_nodes,
        historical_execution,
        merge_continuation,
        submitted_execution,
    )

    prepared = await submitted_execution(app, workflow_id, graph, required={graph_node_id})
    spans["submitted_execution"] = time.monotonic() - started
    lineage_spans: dict[str, float] = {}
    lineage_started = time.monotonic()
    baseline = await workflows_store.get_snapshot(base_snapshot_id) if base_snapshot_id else None
    if baseline and baseline.case_id is not None:
        raise DispatchError("Case snapshots only support full-graph execution")
    if base_snapshot_id and (baseline is None or baseline.workflow_id != workflow_id):
        raise DispatchError("base snapshot does not belong to this workflow")
    frozen_base = (
        await historical_execution(app, baseline, for_selection=True) if baseline else None
    )
    lineage_spans["baseline_load"] = time.monotonic() - lineage_started
    decision_started = time.monotonic()
    decision_step_started = decision_started

    def finish_decision_step(name: str) -> None:
        nonlocal decision_step_started
        now = time.monotonic()
        lineage_spans[f"decision_{name}"] = now - decision_step_started
        decision_step_started = now

    existing_id, existing_state, retryable, head, frozen_case_version = (
        await snapshot_jobs.dispatch_slot_with_head(workflow_id, base_snapshot_id, graph_node_id)
        if base_snapshot_id
        else (None, None, True, None, False)
    )
    if existing_state in (
        JobState.PENDING,
        JobState.ASSIGNED,
        JobState.RUNNING,
        JobState.ORPHANED,
    ):
        raise DispatchError(f"node {graph_node_id!r} already has an active job {existing_id}")
    finish_decision_step("target_slot")
    comparison = prepared
    if frozen_base:
        old_nodes = {n.id: n for n in frozen_base.nodes}
        before_requests = (frozen_base.execution or {}).get("requested_nodes", {})
        after_requests = (prepared.execution or {}).get("requested_nodes", {})
        comparison_nodes = []
        for node in prepared.nodes:
            if (
                node.id != graph_node_id
                and node.id in before_requests
                and node.id in old_nodes
                and not strict_value_equal(node.params, old_nodes[node.id].params)
                and requests_equal(
                    prepared,
                    node,
                    frozen_base,
                    old_nodes.get(node.id),
                    after_requests.get(node.id),
                    before_requests[node.id],
                )
            ):
                # Only the target was path-normalized this submission. Equal
                # effective requests retain the upstream's recorded paths.
                node = node.model_copy(update={"params": old_nodes[node.id].params})
            comparison_nodes.append(node)
        if any(new is not old for new, old in zip(comparison_nodes, prepared.nodes, strict=True)):
            comparison = prepared.model_copy(update={"nodes": comparison_nodes})
    changed = changed_nodes(comparison, frozen_base) if frozen_base else set()
    graph = prepared
    finish_decision_step("recipe_comparison")
    # A non-retryable slot already forces a fork. Protected membership cannot
    # change that decision or the fork's inherited-result selection.
    protected = (
        await jobs_store.protected_graph_nodes(base_snapshot_id)
        if baseline
        and retryable
        and head == base_snapshot_id
        and not frozen_case_version
        and not (frozen_base.execution or {}).get("result_adoption")
        else set()
    )
    finish_decision_step("protected_membership")
    if frozen_base:
        from hololab.gateway.conditional import active_downstream_closures

        changed |= active_downstream_closures(frozen_base, changed) | active_downstream_closures(
            prepared, changed
        )
    finish_decision_step("downstream_changes")
    # A Fork is not merely a boolean outcome: retain the first proven reason
    # on the child snapshot.  This makes an old run explainable without
    # reverse-engineering whichever live catalog happened to be available
    # when it was dispatched.  ``None`` means no Fork was required (or this
    # is the initial snapshot).
    fork_reason: dict[str, Any] | None = None
    if baseline:
        if frozen_case_version:
            fork_reason = {"kind": "frozen_case_version"}
        elif head != base_snapshot_id:
            fork_reason = {"kind": "run_head_changed", "head_snapshot_id": head}
        elif not retryable:
            fork_reason = {
                "kind": "target_slot_not_retryable",
                "graph_node_id": graph_node_id,
                "state": existing_state.value if existing_state else None,
            }
        elif changed & protected:
            fork_reason = {
                "kind": "protected_configuration_changed",
                "graph_node_ids": sorted(changed & protected),
            }
        elif prepared.variables != frozen_base.variables or (
            prepared.variable_values != frozen_base.variable_values
        ):
            fork_reason = {"kind": "workflow_variables_changed"}
    if frozen_base and (frozen_base.execution or {}).get("result_adoption"):
        fork_reason = {"kind": "preserve_zero_execution_run"}
    can_continue = bool(baseline and fork_reason is None)
    # Whole-graph/rerun orchestrators own their not-yet-dispatched slots too.
    # They run beyond the HTTP lock; never append into their frozen run plan.
    if can_continue and any(
        not task.done()
        and task.get_name()
        in (f"hololab-run-{base_snapshot_id}", f"hololab-rerun-{base_snapshot_id}")
        for task in getattr(app.state, "workflow_run_tasks", ())
    ):
        can_continue = False
        if baseline and fork_reason is None:
            fork_reason = {"kind": "base_run_still_orchestrating"}
    finish_decision_step("head_and_run_policy")
    if can_continue:
        old_packs = (frozen_base.execution or {}).get("packs", [])
        new_packs = (prepared.execution or {}).get("packs", [])
        for node in frozen_base.nodes:
            if node.id not in protected or node.kind != "algorithm":
                continue
            old_pack = next(
                (
                    p
                    for p in old_packs
                    if same_package(
                        p["name"], p["version"], node.algorithm_name, node.algorithm_version
                    )
                ),
                None,
            )
            new_pack = next(
                (
                    p
                    for p in new_packs
                    if same_package(
                        p["name"], p["version"], node.algorithm_name, node.algorithm_version
                    )
                ),
                None,
            )
            # A single-node preflight only provides current package evidence
            # for packages it could actually inspect.  A missing entry is
            # therefore *unknown*, not evidence that an unrelated protected
            # node changed.  Only two present, unequal records prove a
            # package declaration changed.  This mirrors the code-identity
            # rule below for absent fresh identity evidence.
            if (
                old_pack is not None
                and new_pack is not None
                and _pack_declaration(old_pack) != _pack_declaration(new_pack)
            ):
                can_continue = False
                fork_reason = {
                    "kind": "protected_pack_changed",
                    "graph_node_id": node.id,
                    "old_pack": old_pack,
                    "new_pack": new_pack,
                }
                break
    # A failed/cancelled attempt can be retried in place only with identical
    # code evidence.  ``code_identity=None`` on the newly prepared graph does
    # not assert that code changed: it means this node was not given fresh
    # identity evidence in this preparation (for example a legacy/unverified
    # node).  It must not turn unrelated protected nodes into a fork.  A real
    # newly captured identity remains a strict comparison against the record.
    if existing_id and retryable and frozen_base:
        old_node = next(n for n in frozen_base.nodes if n.id == graph_node_id)
        new_node = next(n for n in prepared.nodes if n.id == graph_node_id)
        if new_node.code_identity is not None and _code_declaration(
            old_node.code_identity
        ) != _code_declaration(new_node.code_identity):
            can_continue = False
            fork_reason = {
                "kind": "retry_code_identity_changed",
                "graph_node_id": graph_node_id,
            }

    finish_decision_step("pack_and_retry_identity")

    from hololab.gateway.canvas_jobs import canvas_jobs

    finish_decision_step("loader_setup")
    upstream_checked = can_continue

    if can_continue:
        # A canvas input from a sibling branch cannot be appended over an
        # existing run's producer choice. Materialize it into a child instead.
        upstream = {graph_node_id}
        while True:
            parents = {e.source for e in graph.edges if e.target in upstream}
            if parents.issubset(upstream):
                break
            upstream |= parents
        upstream.discard(graph_node_id)
        finish_decision_step("upstream_topology")
        selected = (
            await canvas_jobs(app, workflow_id, prepared, required_slots=upstream)
            if upstream
            else []
        )
        finish_decision_step("upstream_history")
        upstream_jobs = [
            job
            for job in selected
            if job["graph_node_id"] in upstream and not job.get("parent_job_id")
        ]
        if upstream_jobs:
            # One read snapshot for the decision. Keep the same attribution
            # and reuse-origin rules as the frozen input resolver.
            async with app.state.db.read() as conn:
                for job in upstream_jobs:
                    nid = job["graph_node_id"]
                    if (
                        await snapshot_jobs.get_job_at(base_snapshot_id, nid, conn=conn)
                        != job["job_id"]
                    ):
                        can_continue = False
                        fork_reason = {
                            "kind": "upstream_selected_from_other_run",
                            "graph_node_id": nid,
                            "job_id": job["job_id"],
                        }
                        break

        finish_decision_step("upstream_membership")

    lineage_spans["continue_fork_decision"] = time.monotonic() - decision_started
    mutation_started = time.monotonic()
    materialize_s = 0.0
    input_catalog = None
    parent_snapshot_id = None
    committed_snapshot = None
    if can_continue:
        # Constants and other dependency nodes are also frozen evidence.
        while True:
            ancestors = {e.source for e in frozen_base.edges if e.target in protected}
            if ancestors.issubset(protected):
                break
            protected |= ancestors
        graph = merge_continuation(frozen_base, prepared, protected)
        from hololab.gateway.adoption_evidence import adoption_records

        if adoption_records(frozen_base) or "inherited_adoptions" in (frozen_base.execution or {}):
            accepted_adoptions = {}
            selected = await canvas_jobs(
                app, workflow_id, graph, accepted_adoptions=accepted_adoptions
            )
            graph.execution["inherited_adoptions"] = {
                job["graph_node_id"]: accepted_adoptions[job["graph_node_id"]]
                for job in selected
                if not job.get("parent_job_id")
                and job["snapshot_id"] == base_snapshot_id
                and job["graph_node_id"] in accepted_adoptions
                and job["graph_node_id"] != graph_node_id
            }
        input_catalog = registry.catalog_json()
        # Check inputs before changing any evidence on the existing run.
        await _resolve_inputs_from_snapshot(
            app,
            workflow_id=workflow_id,
            target_snapshot_id=base_snapshot_id,
            graph=graph.model_copy(
                update={
                    "edges": [
                        e
                        for e in graph.edges
                        if not is_constant(next(n for n in graph.nodes if n.id == e.source))
                    ]
                }
            ),
            graph_node_id=graph_node_id,
            catalog=input_catalog,
        )
        await workflows_store.extend_snapshot(baseline, graph, protected=protected)
        target_snapshot_id = base_snapshot_id
        operation = "continue"
        lineage_spans["create_extend_snapshot"] = time.monotonic() - mutation_started
    else:
        cleared = downstream_closure(graph, graph_node_id) | {graph_node_id} | changed
        parent_snapshot_id = base_snapshot_id
        if parent_snapshot_id is not None:
            # No schema migration is needed: execution is immutable snapshot
            # evidence and is already persisted in graph_json.  Keep this
            # field on child snapshots only; a first snapshot is a normal
            # initial Continue, not a Fork to explain.
            graph.execution["fork_reason"] = fork_reason or {"kind": "unknown"}
        selection_started = time.monotonic()
        check_parent = None
        if baseline is not None:
            from hololab.gateway.canvas_jobs import fork_parent_members

            members, inherited, ready_slots, check_parent = await fork_parent_members(
                app,
                workflow_id,
                graph,
                baseline,
                frozen_base,
                cleared,
                changed if comparison is graph else None,
            )
            lineage_spans["fork_result_selection"] = time.monotonic() - selection_started
            for edge in graph.edges:
                if (
                    edge.target == graph_node_id
                    and edge.source not in ready_slots
                    and not is_constant(node_by_id[edge.source])
                ):
                    raise DispatchError(
                        f"上游节点 {edge.source!r} 没有可用于本次运行的产物。"
                        "指定父快照中没有可用结果。"
                        "请选择包含该上游结果的快照，或先运行上游节点。"  # noqa: RUF001
                    )
        else:
            from hololab.gateway.canvas_jobs import materialization_members

            accepted_adoptions = {}
            selected = await canvas_jobs(
                app,
                workflow_id,
                graph,
                accepted_adoptions=accepted_adoptions,
                required_slots={node.id for node in graph.nodes} - cleared,
            )
            lineage_spans["fork_result_selection"] = time.monotonic() - selection_started
            inherited = {
                nid: record for nid, record in accepted_adoptions.items() if nid not in cleared
            }
            materialize_started = time.monotonic()
            materialized = await materialization_members(app, selected, cleared)
            members = [(job["job_id"], job["graph_node_id"]) for job in materialized]
            materialize_s = time.monotonic() - materialize_started
        if inherited:
            graph.execution["inherited_adoptions"] = inherited

        snapshot_started = time.monotonic()
        snap = await workflows_store.create_snapshot(
            workflow_id=workflow_id,
            graph=graph,
            parent_snapshot_id=parent_snapshot_id,
            inherited_members=members,
            check_fork_parent=check_parent,
            inherited_write_span=lineage_spans,
            owns_prepared_graph=True,
        )
        lineage_spans["fork_snapshot_commit"] = time.monotonic() - snapshot_started
        lineage_spans["create_extend_snapshot"] = time.monotonic() - mutation_started
        committed_snapshot = snap
        target_snapshot_id = snap.snapshot_id
        operation = "fork" if base_snapshot_id is not None else "continue"
    lineage_spans["materialize"] = materialize_s
    spans["snapshot_and_lineage"] = time.monotonic() - started - spans["submitted_execution"]

    frozen_snapshot = committed_snapshot or await workflows_store.get_snapshot(target_snapshot_id)
    graph = await historical_execution(app, frozen_snapshot, for_selection=True)
    gnode = next(node for node in graph.nodes if node.id == graph_node_id)
    # All dispatch configuration comes from the selected frozen record; input bindings
    # always come from the selected immutable snapshot. Historical reruns use
    # their frozen node through the separate rerun path.
    # -- Resolve inputs from the target snapshot's existing attributions ----
    input_handles = await _resolve_inputs_from_snapshot(
        app,
        workflow_id=workflow_id,
        target_snapshot_id=target_snapshot_id,
        graph=graph,
        graph_node_id=graph_node_id,
        catalog=input_catalog,
    )
    spans["input_resolution"] = time.monotonic() - started - sum(spans.values())

    # -- Assigned node must be online ----------------------------------------
    session = registry.get_session(gnode.assigned_node_id)
    if session is None:
        raise DispatchError(f"assigned compute node {gnode.assigned_node_id!r} is not online")

    # -- Fan-out routing: mirror the check ``run_snapshot`` does at
    # execution.py:111. Without this, a single-node dispatch of an
    # arrayable node with the arrayed toggle on would run the exec
    # ONCE against the array-root handles, and the pack's per-shard
    # input assumptions (e.g. ``{{ inputs.cams }}/cameras.txt``) would
    # blow up. See the header button in AlgorithmNode's card.
    pack_entry: dict[str, Any] | None = next(
        (
            c
            for c in (graph.execution or {}).get("packs", [])
            if same_package(c["name"], c["version"], gnode.algorithm_name, gnode.algorithm_version)
        ),
        None,
    )
    needs_fanout = bool(
        gnode.arrayed_toggle and pack_entry is not None and pack_entry.get("arrayable", False)
    )

    if needs_fanout:
        # Prepare synchronously so we can return the parent job_id in
        # the API response; run the shard loop as a background task so
        # the endpoint stays fire-and-forget (matching the non-fanout
        # branch below). Attribution is now written at parent-job
        # CREATION inside ``_prepare_fanout`` (2026-09-22 refactor); the
        # background task only executes shards and marks terminal state.
        try:
            plan = await _prepare_fanout(
                app,
                snapshot_id=target_snapshot_id,
                workflow_id=workflow_id,
                gnode=gnode,
                pack_entry=pack_entry,
                input_handles=input_handles,
                graph=graph,
            )
        except WorkflowRunError as exc:
            raise DispatchError(str(exc)) from exc
        job_id = plan.parent_job.job_id

        async def _run_shards_in_background() -> None:
            try:
                await _execute_fanout_body(
                    app,
                    snapshot_id=target_snapshot_id,
                    workflow_id=workflow_id,
                    gnode=gnode,
                    plan=plan,
                    job_timeout_s=24 * 3600,
                )
            except WorkflowRunError:
                # Parent already marked FAILED inside the body. Attribution
                # row was written at creation (kept — see the block
                # comment on ``_prepare_fanout``'s attribute call); the
                # resolver's state check turns that into "last attempt
                # failed; re-run it" instead of the wrong "no produced
                # artifact" message. Under Continue-vs-Fork detection,
                # FAILED slots are treated as slot-empty so the retry
                # stays a Continue.
                return
            except Exception:
                log.exception(
                    "dispatch fan-out task crashed unexpectedly",
                    parent_job_id=plan.parent_job.job_id,
                    graph_node=gnode.id,
                )
                return
            # Success path: no follow-up attribute needed — the row
            # already exists (idempotent INSERT OR IGNORE). Kept as a
            # doc-comment marker.

        # Retain a reference so the GC doesn't reap the background task
        # mid-run (RUF006). Same pattern as ``app.py`` uses for full
        # ``workflow_run_tasks``.
        fanout_task = asyncio.create_task(
            _run_shards_in_background(),
            name=f"dispatch-fanout-{plan.parent_job.job_id}",
        )
        _bg_tasks: set[asyncio.Task[None]] = getattr(app.state, "dispatch_fanout_tasks", set())
        _bg_tasks.add(fanout_task)
        fanout_task.add_done_callback(_bg_tasks.discard)
        app.state.dispatch_fanout_tasks = _bg_tasks
    else:
        # Non-fanout: fire-and-forget dispatch. Attribution is written
        # at job creation inside ``_dispatch_job`` (see the block
        # comment on its ``snapshot_jobs`` parameter). The WS
        # ``job_done`` handler's own attribute call remains as
        # defense-in-depth (idempotent INSERT OR IGNORE).
        job_id = await _dispatch_job(
            registry=registry,
            store=jobs_store,
            hub=hub,
            snapshot_id=target_snapshot_id,
            workflow_id=workflow_id,
            gnode=gnode,
            input_handles=input_handles,
            pack_entry=pack_entry,
            snapshot_jobs=snapshot_jobs,
            db=app.state.db,
        )
    spans["job_create_db_ws"] = time.monotonic() - started - sum(spans.values())

    result: dict[str, Any] = {
        "snapshot_id": target_snapshot_id,
        "job_id": job_id,
        # Both states have been persisted and broadcast before returning:
        # regular dispatch has sent the ASSIGNED job to its node; fan-out has
        # created an attributed PENDING parent and schedules its shards next.
        # Echo it so the initiating tab can paint an honest in-flight badge
        # even if its WS frame arrives after this HTTP response.
        "state": (JobState.PENDING if needs_fanout else JobState.ASSIGNED).value,
        "graph_node_id": gnode.id,
        "algorithm_name": gnode.algorithm_name,
        "algorithm_version": gnode.algorithm_version,
        "operation": operation,
    }
    if parent_snapshot_id is not None:
        result["parent_snapshot_id"] = parent_snapshot_id
        result["forked_at"] = graph_node_id
        result["fork_reason"] = fork_reason or {"kind": "unknown"}
    log.info(
        "single-node dispatch profile",
        workflow_id=workflow_id,
        graph_node_id=graph_node_id,
        job_id=job_id,
        fork_reason=fork_reason,
        decision_upstream_checked=upstream_checked,
        lock_wait_s=round(lock_wait_s, 4),
        total_s=round(time.monotonic() - started, 4),
        **{f"{name}_s": round(value, 4) for name, value in spans.items()},
        **{f"lineage_{name}_s": round(value, 4) for name, value in lineage_spans.items()},
    )
    return result


async def _resolve_inputs_from_snapshot(
    app: FastAPI,
    *,
    workflow_id: str,
    target_snapshot_id: str,
    graph: WorkflowGraph,
    graph_node_id: str,
    catalog: list[dict[str, Any]] | None = None,
) -> dict[str, str]:
    """Read every incoming edge's upstream artifact from the snapshot.

    Under the lineage-first model, all upstream artifacts a job consumes
    must already be attributed to the same snapshot the new job is
    joining. That's the closure invariant. This helper resolves each
    input port → handle_id by:

      1. Following the edge to its source graph node.
      2. Looking up the job attributed to that source in the target
         snapshot (via ``snapshot_jobs.get_job_at``).
      3. Fetching that job's state (via ``jobs_store.get``) and
         branching:

         * ``DONE`` → look up its registered handles and wire the port.
         * ``PENDING / ASSIGNED / RUNNING`` → the upstream is still
           producing the artifact. Raise DispatchError with the shard
           progress so the operator waits instead of re-dispatching.
         * Other non-DONE states (including INTERRUPTED / ORPHANED)
           → the last attempt did not finish producing
           anything. Raise DispatchError telling the operator to
           re-run (a fresh dispatch will Continue on the same
           snapshot per ``dispatch_graph_node``'s "skip terminal-fail
           on Continue-vs-Fork" rule).

    A ``None`` from ``get_job_at`` means the slot has never been
    attempted in this snapshot — raise the original "run it first"
    message so the operator knows to trigger the upstream.

    Semantics upgrade (2026-09-22 refactor): attribution is now written
    at job CREATION (see ``_prepare_fanout`` and ``_dispatch_job``), so
    ``get_job_at`` returns a job as soon as it's dispatched, not only
    after DONE. The prior helper ``find_inflight_for_graph_node`` was a
    transitional workaround for the old "attribute-on-DONE" model and
    is no longer used.
    """

    wired: dict[str, str] = {}
    node_by_id = {node.id: node for node in graph.nodes}
    consumer = node_by_id[graph_node_id]
    from hololab.constants import is_constant
    from hololab.gateway.artifact_lifecycle import resolve_job_origin
    from hololab.gateway.conditional import (
        is_unselected_if_input_edge,
        resolve_effective_source,
        resolve_graph_routing,
        resolve_target_routing,
    )
    from hololab.gateway.constants import ensure_input

    routing = resolve_graph_routing(graph, use_frozen=True)
    target_routing = (
        resolve_target_routing(graph, graph_node_id, base_routing=routing)
        if graph_node_id in routing.inactive_nodes
        else routing
    )
    constant_edges = []
    upstream_edges = []
    for edge in graph.edges:
        if edge.target != graph_node_id or is_unselected_if_input_edge(
            graph, target_routing, edge, node_by_id=node_by_id
        ):
            continue
        resolved = resolve_effective_source(graph, target_routing, edge.source, edge.sourceHandle)
        if resolved is None:
            raise DispatchError(
                f"IF 节点 {edge.source!r} 未能解析有效上游输入，请检查条件或选中分支连线"  # noqa: RUF001
            )
        real_src, real_port = resolved
        if is_constant(node_by_id[real_src]):
            constant_edges.append((edge, real_src))
        else:
            upstream_edges.append((edge, real_src, real_port))

    # The old path opened three independent read transactions for every
    # upstream edge (snapshot membership -> job -> handles). Under writer
    # contention that made even one-input nodes spend hundreds of milliseconds
    # awaiting the database pool. Keep the exact parent-preferred selection,
    # but resolve the complete direct-upstream set through one read connection.
    upstream_read = app.state.db.read() if upstream_edges else contextlib.nullcontext()
    async with upstream_read as conn:
        for edge, source_gnode, source_port in upstream_edges:
            async with conn.execute(
                """
                WITH candidates AS (
                    SELECT j.job_id, j.parent_job_id, j.created_ts
                    FROM snapshot_jobs sj
                    JOIN jobs j ON j.job_id = sj.job_id
                    WHERE sj.snapshot_id = ? AND sj.graph_node_id = ?
                )
                SELECT COALESCE(
                    (SELECT job_id FROM candidates WHERE parent_job_id IS NULL
                     ORDER BY created_ts DESC LIMIT 1),
                    (SELECT parent_job_id FROM candidates WHERE parent_job_id IS NOT NULL
                     ORDER BY created_ts DESC LIMIT 1)
                )
                """,
                (target_snapshot_id, source_gnode),
            ) as cur:
                row = await cur.fetchone()
            upstream_job_id = await resolve_job_origin(conn, row[0]) if row and row[0] else None
            # Recheck cross-version membership using the normal effective-result selector
            # before handing a frozen producer's output to a current consumer.
            if upstream_job_id is not None:
                async with conn.execute(
                    "SELECT algorithm_version FROM jobs WHERE job_id=?", (upstream_job_id,)
                ) as identity:
                    producer_version = await identity.fetchone()
                if (
                    producer_version
                    and producer_version[0] != node_by_id[source_gnode].algorithm_version
                ):
                    from hololab.gateway.canvas_jobs import canvas_jobs

                    node = node_by_id[source_gnode]
                    pack = next(
                        (
                            p
                            for p in app.state.registry.catalog_json()
                            if (p["name"], p["version"])
                            == (node.algorithm_name, node.algorithm_version)
                        ),
                        {},
                    )
                    locations = pack.get("locations_by_node", {}).get(node.assigned_node_id, [])
                    installed = [
                        loc.get("code_sha256") for loc in locations if loc.get("effective")
                    ]
                    expected = next(
                        (
                            p.get("code_sha256")
                            for p in (graph.execution or {}).get("packs", [])
                            if (p["name"], p["version"])
                            == (node.algorithm_name, node.algorithm_version)
                        ),
                        None,
                    )
                    if not expected or installed != [expected]:
                        raise DispatchError("Adopted producer target installation changed")
                    effective = await canvas_jobs(
                        app, workflow_id, graph, required_slots={source_gnode}
                    )
                    if not any(
                        j["graph_node_id"] == source_gnode and j["job_id"] == upstream_job_id
                        for j in effective
                    ):
                        raise DispatchError("Adopted source is no longer effective")
            if upstream_job_id is None:
                # No attribution row at all — the upstream slot has never
                # been dispatched in this snapshot.
                raise DispatchError(
                    f"上游节点 {source_gnode!r} 没有可用于本次运行的产物。"
                    "画布上的历史结果可能来自另一条运行分支，不能直接作为这里的输入；"  # noqa: RUF001
                    "请先在当前流程中重新运行该上游链路，再运行本节点。"  # noqa: RUF001
                )
            async with conn.execute(
                "SELECT state, progress_current, progress_total, expected_shards "
                "FROM jobs WHERE job_id=?",
                (upstream_job_id,),
            ) as cur:
                upstream_job = await cur.fetchone()
            if upstream_job is None:
                raise DispatchError(
                    f"upstream graph node {source_gnode!r} attribution points at "
                    f"unknown job {upstream_job_id!r}; re-run to recover"
                )
            state = JobState(upstream_job[0])
            if state in (JobState.PENDING, JobState.ASSIGNED, JobState.RUNNING):
                shards_done = upstream_job[1]
                shards_total = upstream_job[2] or upstream_job[3]
                if shards_done is not None and shards_total is not None:
                    progress = f" ({shards_done}/{shards_total} shards done)"
                elif shards_total is not None:
                    progress = f" (0/{shards_total} shards done)"
                else:
                    progress = ""
                raise DispatchError(
                    f"upstream graph node {source_gnode!r} is still {state.value}"
                    f"{progress}; wait for it to finish, then retry"
                )
            if state != JobState.DONE:
                raise DispatchError(
                    f"upstream graph node {source_gnode!r} last attempt {state.value}; re-run it"
                )
            async with conn.execute(
                "SELECT output_port_name, handle_id FROM handles "
                "WHERE job_id=? AND deleted_ts IS NULL",
                (upstream_job_id,),
            ) as cur:
                by_port = {row[0]: row[1] for row in await cur.fetchall() if row[0]}
            handle_id = by_port.get(source_port)
            if handle_id is None:
                raise DispatchError(
                    f"upstream graph node {source_gnode!r} produced no output for port "
                    f"{source_port!r}"
                )
            wired[edge.targetHandle] = handle_id

    for edge, real_src in constant_edges:
        source = node_by_id[real_src]
        try:
            wired[edge.targetHandle] = await ensure_input(app, target_snapshot_id, source, consumer)
        except ValueError as exc:
            raise DispatchError(str(exc)) from exc

    from hololab.gateway.constants import ensure_inline_inputs

    try:
        wired = await ensure_inline_inputs(app, target_snapshot_id, consumer, wired)
        consumer_key = package_key(consumer.algorithm_name, consumer.algorithm_version)
        if catalog is None:
            catalog = app.state.registry.catalog_json(keys={consumer_key})
        entry = next(
            (p for p in catalog if package_key(p["name"], p["version"]) == consumer_key),
            None,
        )
        if entry:
            for name, spec in entry["inputs"].items():
                if spec.get("required", True) and name not in wired:
                    raise DispatchError(
                        f"required input {name!r} has no connection or literal value"
                    )
        return wired
    except ValueError as exc:
        raise DispatchError(str(exc)) from exc
