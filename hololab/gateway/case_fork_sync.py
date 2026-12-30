"""Cross-version same-Case upstream inheritance and shared-canvas Case run sync.

When one Case runs a changed node and freezes a new shared canvas definition
(``case_versions.version_id``):
1. Downstream edits never invalidate unaffected upstream results in the same
   Case. A single-node run on the new version forks from the Case's latest
   published snapshot (even across versions) and inherits all valid unaffected
   upstream jobs (including fan-out parents).
2. Sibling Cases sharing the same workflow canvas automatically receive their
   own persisted Run (``case_attempts`` + ``snapshots``) pointing to that exact
   same ``version_id``. Each Case keeps its own variable values and inherits
   only its own unaffected valid upstream jobs; unexecuted / changed nodes stay
   honestly pending (``mode='sync'``, ``state='pending'``) with zero forged
   execution.
"""

from __future__ import annotations

import copy
import json
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass

from anyio import to_thread
from fastapi import HTTPException

from hololab.gateway.artifact_lifecycle import (
    validate_input_references,
    validate_job_references,
)
from hololab.gateway.case_lineage import (
    ExpectedNodeIdentity,
    parse_code_identity_sha256,
)
from hololab.gateway.preparation import (
    async_catalog_for_graph,
    digest,
    resolve_recipe,
    semantic_node,
)
from hololab.gateway.workflows import WorkflowGraph, is_task_node
from hololab.logging import get_logger

log = get_logger("gateway.case_fork_sync")


@dataclass(frozen=True)
class ParentAttemptRow:
    snapshot_id: str
    version_id: str
    mode: str | None
    target_node_id: str | None
    case_revision: str
    lineage_revision: str
    values_json: str | None = None


def manual_fork_witness(
    *,
    workflow_id: str,
    case_id: str,
    version_id: str,
    source_version_id: str,
    revision: str,
    source_snapshot_id: str,
    graph_node_id: str,
    job_id: str,
    origin_snapshot_id: str,
    origin_version_id: str,
) -> str:
    """Cryptographic provenance proof binding cross-version / synced inheritance."""
    return digest(
        [
            "manual-fork",
            workflow_id,
            case_id,
            version_id,
            source_version_id,
            revision,
            source_snapshot_id,
            graph_node_id,
            job_id,
            origin_snapshot_id,
            origin_version_id,
        ]
    )


def _parse_values_json(raw: str | None) -> dict | None:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _effective_node_params(node, graph: WorkflowGraph, values: dict) -> dict:
    """Resolve ONLY the variables used by ``node`` onto its effective params.

    Matches pre-Cases ``preparation.resolve_recipe`` value resolution so:
    - unrelated variables never affect this node,
    - renaming a variable (or replacing it with the same literal) while keeping
      the same resolved value yields an identical effective param dict.
    """
    effective = dict(node.params or {})
    for param, var_name in (node.param_bindings or {}).items():
        decl = graph.variables.get(var_name)
        val = values.get(var_name, decl.default if decl is not None else None)
        if decl is not None and decl.type == "float" and type(val) in (int, float):
            with suppress(OverflowError):
                val = float(val)
        effective[param] = val
    return effective


def _node_effective_signature(node, graph: WorkflowGraph, values: dict, *, routing=None) -> dict:
    """Pre-Cases semantic identity of a node: algorithm version, SHA, effective params."""
    from hololab.constants import is_conditional

    if is_conditional(node):
        decision = routing.decisions.get(node.id) if routing is not None else None
        return {
            "id": node.id,
            "kind": node.kind,
            "operation": node.operation,
            "status": decision.status if decision is not None else None,
            "selected_port": decision.selected_port if decision is not None else None,
            "resolved_source": decision.resolved_source if decision is not None else None,
        }
    sig = semantic_node(node)
    sig["params"] = _effective_node_params(node, graph, values)
    sig["code_sha256"] = (
        (node.code_identity or {}).get("sha256") if node.kind == "algorithm" else None
    )
    return sig


def invalidated_nodes_between_states(
    current_graph: WorkflowGraph,
    current_values: dict,
    parent_graph: WorkflowGraph,
    parent_values: dict | None,
    *,
    fail_closed_on_missing_parent_values: bool = False,
) -> set[str]:
    """Return nodes invalidated between parent and current execution states (plus downstream).

    Reuses pre-Cases ``semantic_node`` semantics: each node is judged strictly
    by its own algorithm name/version, ``code_identity.sha256``, resolved
    effective parameters (only variables bound to this node), and actual
    incoming edges. Global Case revisions, canvas version IDs, unrelated
    variables, or variable renames with the same resolved value never
    invalidate an unaffected node. Invalidation propagates strictly downstream
    along active edges (unselected IF branches never invalidate downstream).
    """
    from hololab.constants import is_conditional, is_portal
    from hololab.gateway.conditional import (
        downstream_closures_within_branches,
        is_unselected_if_input_edge,
        resolve_graph_routing,
        with_all_if_decisions,
    )
    from hololab.gateway.portals import semantic_incoming_edge_tuple

    cosmetic = {"view", "comment"}
    current_nodes = {
        n.id: n for n in current_graph.nodes if n.kind not in cosmetic and not is_portal(n)
    }
    parent_nodes = {
        n.id: n for n in parent_graph.nodes if n.kind not in cosmetic and not is_portal(n)
    }
    effective_parent_values = parent_values if parent_values is not None else {}
    cur_routing = with_all_if_decisions(
        current_graph,
        resolve_graph_routing(current_graph, variable_values=current_values),
        variable_values=current_values,
    )
    parent_routing = with_all_if_decisions(
        parent_graph,
        resolve_graph_routing(parent_graph, variable_values=effective_parent_values),
        variable_values=effective_parent_values,
    )

    changed = set(current_nodes) ^ set(parent_nodes)

    def incoming(graph: WorkflowGraph, valid_ids: set[str], routing) -> dict[str, list[tuple]]:
        node_map = {n.id: n for n in graph.nodes}
        result: dict[str, list[tuple]] = {}
        for edge in graph.edges:
            if is_unselected_if_input_edge(graph, routing, edge, node_by_id=node_map):
                continue
            if edge.target not in valid_ids:
                continue
            src_id, src_port, tgt_port = semantic_incoming_edge_tuple(
                graph, edge, node_by_id=node_map
            )
            if src_id in valid_ids or src_id.startswith("__unresolved_portal__:"):
                result.setdefault(edge.target, []).append((src_id, src_port, tgt_port))
        return {nid: sorted(edges) for nid, edges in result.items()}

    current_in = incoming(current_graph, set(current_nodes), cur_routing)
    parent_in = incoming(parent_graph, set(parent_nodes), parent_routing)

    for nid in current_nodes.keys() & parent_nodes.keys():
        cur_node = current_nodes[nid]
        old_node = parent_nodes[nid]
        if fail_closed_on_missing_parent_values and parent_values is None:
            if cur_node.param_bindings or old_node.param_bindings:
                changed.add(nid)
                continue
            if is_conditional(cur_node) or is_conditional(old_node):
                cur_dec = cur_routing.decisions.get(nid)
                if cur_dec is None or cur_dec.referenced_variables:
                    changed.add(nid)
                    continue
        cur_sig = _node_effective_signature(
            cur_node, current_graph, current_values, routing=cur_routing
        )
        old_sig = _node_effective_signature(
            old_node, parent_graph, effective_parent_values, routing=parent_routing
        )
        if digest(cur_sig) != digest(old_sig) or current_in.get(nid) != parent_in.get(nid):
            changed.add(nid)

    if not changed:
        return set()
    return (
        changed
        | downstream_closures_within_branches(parent_graph, changed, parent_routing)
        | downstream_closures_within_branches(current_graph, changed, cur_routing)
    )


def invalidated_nodes_between_versions(
    current_graph: WorkflowGraph,
    parent_graph: WorkflowGraph,
) -> set[str]:
    """Graph-only convenience wrapper over ``invalidated_nodes_between_states``."""
    return invalidated_nodes_between_states(
        current_graph,
        current_graph.variable_values or {},
        parent_graph,
        parent_graph.variable_values or {},
    )


async def has_case_attempt_revisions_view(conn) -> bool:
    """Detect whether the production ``case_attempt_revisions`` view is present."""
    async with conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='view' AND name='case_attempt_revisions'"
    ) as cur:
        return await cur.fetchone() is not None


async def find_latest_case_parent(
    conn,
    *,
    workflow_id: str,
    case_id: str,
    version_id: str,
    revision: str,
    before_attempt_id: str | None = None,
) -> ParentAttemptRow | None:
    """Find the latest published snapshot for a Case at ``revision``.

    Prefers the exact same ``version_id`` first; if none exists yet on the new
    version, falls back to the Case's latest published snapshot across prior
    versions at the same revision so unaffected upstream results carry forward.
    """
    use_view = await has_case_attempt_revisions_view(conn)
    table = "case_attempt_revisions" if use_view else "case_attempts"
    rev_col = "lineage_revision" if use_view else "case_revision"
    rev_select = "case_revision, lineage_revision" if use_view else "case_revision, case_revision"

    before_clause = ""
    before_args: tuple = ()
    if before_attempt_id is not None:
        if use_view:
            before_clause = (
                " AND attempt_id IN ("
                "SELECT attempt_id FROM case_attempts "
                "WHERE rowid < (SELECT rowid FROM case_attempts WHERE attempt_id=?))"
            )
            order_clause = (
                "ORDER BY (SELECT rowid FROM case_attempts ca "
                "WHERE ca.attempt_id=case_attempt_revisions.attempt_id) DESC LIMIT 1"
            )
        else:
            before_clause = " AND rowid < (SELECT rowid FROM case_attempts WHERE attempt_id=?)"
            order_clause = "ORDER BY rowid DESC LIMIT 1"
        before_args = (before_attempt_id,)
    else:
        order_clause = (
            "ORDER BY (SELECT rowid FROM case_attempts ca "
            "WHERE ca.attempt_id=case_attempt_revisions.attempt_id) DESC LIMIT 1"
            if use_view
            else "ORDER BY rowid DESC LIMIT 1"
        )

    # 1. Same-version + same-revision published parent (fast path).
    # 2. Same-version + any prior revision (e.g. user filled/edited a downstream variable).
    # 3. Cross-version + same-revision published parent (e.g. downstream node edited/restored).
    # 4. Cross-version + any prior revision (both downstream node and downstream variable changed).
    queries = (
        (
            f"""
            SELECT snapshot_id, version_id, mode, target_node_id, {rev_select}, values_json
            FROM {table}
            WHERE workflow_id=? AND case_id=? AND version_id=? AND {rev_col}=?
              AND snapshot_id IS NOT NULL
              AND (target_node_id IS NULL OR snapshot_published=1)
              {before_clause}
            {order_clause}
            """,
            (workflow_id, case_id, version_id, revision, *before_args),
        ),
        (
            f"""
            SELECT snapshot_id, version_id, mode, target_node_id, {rev_select}, values_json
            FROM {table}
            WHERE workflow_id=? AND case_id=? AND version_id=?
              AND snapshot_id IS NOT NULL
              AND (target_node_id IS NULL OR snapshot_published=1)
              {before_clause}
            {order_clause}
            """,
            (workflow_id, case_id, version_id, *before_args),
        ),
        (
            f"""
            SELECT snapshot_id, version_id, mode, target_node_id, {rev_select}, values_json
            FROM {table}
            WHERE workflow_id=? AND case_id=? AND {rev_col}=?
              AND snapshot_id IS NOT NULL
              AND (target_node_id IS NULL OR snapshot_published=1)
              {before_clause}
            {order_clause}
            """,
            (workflow_id, case_id, revision, *before_args),
        ),
        (
            f"""
            SELECT snapshot_id, version_id, mode, target_node_id, {rev_select}, values_json
            FROM {table}
            WHERE workflow_id=? AND case_id=?
              AND snapshot_id IS NOT NULL
              AND (target_node_id IS NULL OR snapshot_published=1)
              {before_clause}
            {order_clause}
            """,
            (workflow_id, case_id, *before_args),
        ),
    )
    for sql, args in queries:
        async with conn.execute(sql, args) as cur:
            row = await cur.fetchone()
        if row is not None:
            return ParentAttemptRow(*row)
    return None


async def load_case_version_graph(
    conn, app, workflow_id: str, version_id: str
) -> WorkflowGraph | None:
    """Load a frozen ``case_versions`` graph (using the in-memory cache when available)."""
    from hololab.gateway.cases import _cache_case_version, _version_cache

    async with conn.execute(
        "SELECT 1 FROM case_versions WHERE workflow_id=? AND version_id=?",
        (workflow_id, version_id),
    ) as cur:
        if await cur.fetchone() is None:
            return None
    cache = _version_cache(app)
    cached = cache.get(version_id)
    if cached is not None:
        return cached.graph
    async with conn.execute(
        "SELECT definition_json FROM case_versions WHERE workflow_id=? AND version_id=?",
        (workflow_id, version_id),
    ) as cur:
        row = await cur.fetchone()
    if not row:
        return None
    parsed = await to_thread.run_sync(WorkflowGraph.model_validate_json, row[0])
    record = await to_thread.run_sync(_cache_case_version, app, version_id, parsed)
    return record.graph


def expected_nodes_map(graph: WorkflowGraph) -> dict[str, ExpectedNodeIdentity]:
    return {
        node.id: ExpectedNodeIdentity(
            algorithm_name=node.algorithm_name,
            algorithm_version=node.algorithm_version,
            code_sha256=(node.code_identity or {}).get("sha256"),
        )
        for node in graph.nodes
        if node.kind == "algorithm" and node.algorithm_name and node.algorithm_version
    }


async def compute_retained_members(
    conn,
    app,
    *,
    workflow_id: str,
    case_id: str,
    current_version_id: str,
    current_graph: WorkflowGraph,
    prepared_graph: WorkflowGraph,
    revision: str,
    parent_row: ParentAttemptRow | None,
    target: str | None = None,
) -> dict[str, tuple[str, str, str]]:
    """Compute unaffected valid upstream members inheritable from ``parent_row``."""
    from hololab.gateway.case_node_run import load_parent_members

    if parent_row is None:
        return {}

    same_version = parent_row.version_id == current_version_id
    same_revision = revision in {parent_row.case_revision, parent_row.lineage_revision}
    if same_version:
        parent_graph = current_graph
    else:
        parent_graph = await load_case_version_graph(conn, app, workflow_id, parent_row.version_id)
        if parent_graph is None:
            return {}

    current_values = prepared_graph.variable_values or {}
    parent_values = _parse_values_json(parent_row.values_json)
    if same_version and same_revision and parent_values is None:
        structural_invalidated: set[str] = set()
    else:
        structural_invalidated = await to_thread.run_sync(
            lambda: invalidated_nodes_between_states(
                current_graph,
                current_values,
                parent_graph,
                parent_values,
                fail_closed_on_missing_parent_values=not same_revision,
            )
        )

    parent_expected = expected_nodes_map(parent_graph)
    parent_revisions = {
        r
        for r in (parent_row.case_revision, parent_row.lineage_revision, revision)
        if r is not None
    }
    latest = await load_parent_members(
        conn,
        workflow_id=workflow_id,
        case_id=case_id,
        version=parent_row.version_id,
        parent=parent_row.snapshot_id,
        parent_mode=parent_row.mode,
        parent_target_node_id=parent_row.target_node_id,
        parent_revisions=parent_revisions,
        expected_nodes=parent_expected,
    )

    version_pinned_exec = (current_graph.execution or {}).get("pinned_upstream_identities")
    pinned_node_ids = (
        set(version_pinned_exec.get("nodes", ()))
        if isinstance(version_pinned_exec, dict)
        and isinstance(version_pinned_exec.get("nodes"), dict)
        else set()
    )
    current_expected = expected_nodes_map(current_graph)
    if (not same_version or pinned_node_ids) and latest:
        # Defense-in-depth for cross-version inheritance and pinned versions:
        # confirm recorded code_sha256 in job_code_identities matches the
        # current version's expected code_sha256. For pinned nodes, a missing
        # job_code_identities row (rec is None) MUST fail closed so unverified
        # historical jobs are never inherited or stamped as pinned/recorded.
        eligible_job_ids = [
            job_id
            for nid, (job_id, _, _, ok) in latest.items()
            if ok
            and nid not in structural_invalidated
            and nid in current_expected
            and (not same_version or nid in pinned_node_ids)
        ]
        recorded_shas: dict[str, str | None] = {}
        if eligible_job_ids:
            placeholders = ",".join("?" for _ in eligible_job_ids)
            async with conn.execute(
                f"SELECT job_id, record_json FROM job_code_identities WHERE job_id IN ({placeholders})",
                eligible_job_ids,
            ) as cur:
                for jid, rec_json in await cur.fetchall():
                    recorded_shas[jid] = parse_code_identity_sha256(rec_json)
        for nid, (job_id, origin_snap, origin_ver, ok) in list(latest.items()):
            if not ok:
                continue
            if same_version and nid not in pinned_node_ids:
                continue
            exp = current_expected.get(nid)
            if exp is not None and exp.code_sha256:
                rec = recorded_shas.get(job_id)
                if nid in pinned_node_ids:
                    if rec != exp.code_sha256:
                        latest[nid] = (job_id, origin_snap, origin_ver, False)
                elif rec is not None and rec != exp.code_sha256:
                    latest[nid] = (job_id, origin_snap, origin_ver, False)

    nodes_map = {n.id: n for n in prepared_graph.nodes}
    current_nodes_map = {n.id: n for n in current_graph.nodes}
    if (not same_revision or not same_version) and latest:
        # Defense-in-depth: confirm each retained candidate job's frozen
        # params_json actually matches the node's current resolved effective
        # params for every key recorded on the job.
        param_candidates = [
            (nid, job_id)
            for nid, (job_id, _, _, ok) in latest.items()
            if ok and nid not in structural_invalidated and nid in current_nodes_map
        ]
        if param_candidates:
            job_ids = [job_id for _, job_id in param_candidates]
            placeholders = ",".join("?" for _ in job_ids)
            recorded_params: dict[str, dict | None] = {}
            async with conn.execute(
                f"SELECT job_id, params_json FROM jobs WHERE job_id IN ({placeholders})",
                job_ids,
            ) as cur:
                for jid, raw_params in await cur.fetchall():
                    recorded_params[jid] = _parse_values_json(raw_params)
            for nid, job_id in param_candidates:
                frozen_params = recorded_params.get(job_id)
                if not frozen_params:
                    continue
                cur_effective = _effective_node_params(
                    current_nodes_map[nid], current_graph, current_values
                )
                if any(
                    param in frozen_params and digest(frozen_params.get(param)) != digest(val)
                    for param, val in cur_effective.items()
                ):
                    orig_snap, orig_ver = latest[nid][1], latest[nid][2]
                    latest[nid] = (job_id, orig_snap, orig_ver, False)

    from hololab.gateway.conditional import (
        downstream_closures_within_branches,
        resolve_graph_routing,
    )

    routing = resolve_graph_routing(prepared_graph, use_frozen=True)
    unavailable = {
        node.id
        for node in prepared_graph.nodes
        if is_task_node(node) and not latest.get(node.id, (None, None, None, False))[3]
    }
    roots = set(unavailable) | set(structural_invalidated)
    if target is not None:
        roots.add(target)
    invalidated = structural_invalidated | downstream_closures_within_branches(
        prepared_graph, roots, routing
    )
    return {
        node: (job, origin, origin_version)
        for node, (job, origin, origin_version, eligible) in latest.items()
        if eligible and node in nodes_map and node not in invalidated
    }


def build_case_inheritance_rows(
    *,
    workflow_id: str,
    case_id: str,
    version_id: str,
    parent_snapshot_id: str | None,
    parent_version_id: str | None,
    revision: str,
    retained: dict[str, tuple[str, str, str]],
    is_sync: bool = False,
) -> list[tuple[str, str, str, str, str, str, str]]:
    if not retained or parent_snapshot_id is None or parent_version_id is None:
        return []
    rows = []
    for node, (job, origin, origin_version) in retained.items():
        # Never downgrade a cross-version inherited node (origin_version != version_id)
        # to a legacy "manual" witness that omits origin_version_id; otherwise deleting
        # the origin snapshot breaks provenance verification on the next hop.
        use_legacy_manual = (
            parent_version_id == version_id and origin_version == version_id and not is_sync
        )
        if use_legacy_manual:
            witness = digest(
                [
                    "manual",
                    workflow_id,
                    case_id,
                    version_id,
                    revision,
                    parent_snapshot_id,
                    node,
                    job,
                    origin,
                ]
            )
        else:
            witness = manual_fork_witness(
                workflow_id=workflow_id,
                case_id=case_id,
                version_id=version_id,
                source_version_id=parent_version_id,
                revision=revision,
                source_snapshot_id=parent_snapshot_id,
                graph_node_id=node,
                job_id=job,
                origin_snapshot_id=origin,
                origin_version_id=origin_version,
            )
        rows.append(
            (
                node,
                job,
                parent_snapshot_id,
                parent_version_id,
                origin,
                origin_version,
                witness,
            )
        )
    return rows


def _prepare_synced_case_graph(
    definition: WorkflowGraph,
    values: dict,
    catalog: list[dict] | None,
    *,
    triggering_case_id: str,
    version_id: str,
    parent_row: ParentAttemptRow | None,
) -> WorkflowGraph:
    """Build a Case-isolated graph for an auto-synced sibling Run (no RPCs)."""
    base = definition.model_copy(deep=True)
    base.variable_values = copy.deepcopy(values)
    code_by_id = {n.id: copy.deepcopy(n.code_identity) for n in definition.nodes}
    assigned_by_id = {n.id: n.assigned_node_id for n in definition.nodes}
    result = base
    if catalog is not None:
        try:
            resolved = resolve_recipe(
                base, catalog, tolerate_parameter_errors=True, parameter_mode="display"
            )
            for node in resolved.nodes:
                node.code_identity = code_by_id.get(node.id)
                if node.assigned_node_id is None:
                    node.assigned_node_id = assigned_by_id.get(node.id)
            result = resolved
        except Exception:
            result = base
    execution = dict(result.execution or {})
    execution["canvas_sync"] = {
        "kind": "shared_canvas_version",
        "triggering_case_id": triggering_case_id,
        "version_id": version_id,
        "source_snapshot_id": parent_row.snapshot_id if parent_row else None,
        "source_version_id": parent_row.version_id if parent_row else None,
    }
    result.execution = execution
    return result


async def _load_all_cases_for_sync(conn, app, workflow_id: str, draft) -> list[dict]:
    """Load all Cases cleanly under both repo and production schemas."""
    from hololab.gateway import cases as cases_mod

    try:
        rows = await cases_mod.case_rows(conn, workflow_id, draft)
    except TypeError:
        rows = await cases_mod.case_rows(conn, workflow_id)
    return rows


def _extract_case_values(case: dict, definition: WorkflowGraph, draft) -> dict:
    from hololab.gateway import cases as cases_mod

    default_case_id = getattr(cases_mod, "DEFAULT_CASE", None)
    default_values_fn = getattr(cases_mod, "default_values_by_key", None)
    if (
        default_case_id is not None
        and callable(default_values_fn)
        and case["case_id"] == default_case_id
        and draft is not None
    ):
        overrides = default_values_fn(draft.graph)
    else:
        overrides = case.get("values") or {}
    values = {}
    for name, declaration in definition.variables.items():
        key = cases_mod.case_variable_key(name, declaration)
        if key in overrides:
            values[name] = copy.deepcopy(overrides[key])
    return values


async def sync_sibling_cases_to_version(
    app,
    *,
    workflow_id: str,
    version_id: str,
    definition: WorkflowGraph,
    triggering_case_id: str,
    catalog: list[dict] | None = None,
) -> list[dict]:
    """Eagerly create isolated pending Runs on ``version_id`` for sibling Cases.

    Every non-active sibling Case without an existing attempt on ``version_id``
    receives its own persisted ``case_attempts`` (``mode='sync'``,
    ``state='pending'``) and ``snapshots`` row pointing to the shared
    ``version_id``. Each Case freezes its own variable values and inherits ONLY
    its own unaffected valid upstream jobs; unexecuted / changed nodes remain
    pending with zero forged jobs.
    """
    draft = await app.state.workflows.get_draft(workflow_id)
    if draft is None:
        return []

    async with app.state.db.read() as conn:
        all_cases = await _load_all_cases_for_sync(conn, app, workflow_id, draft)

    sibling_ids = [row["case_id"] for row in all_cases if row["case_id"] != triggering_case_id]
    if not sibling_ids:
        return []

    resolved_catalog = catalog
    if resolved_catalog is None:
        registry = getattr(app.state, "registry", None)
        if registry is not None:
            try:
                resolved_catalog = await async_catalog_for_graph(registry, definition)
            except Exception:
                resolved_catalog = None

    created: list[dict] = []
    for sibling_id in sibling_ids:
        try:
            entry = await _sync_one_sibling_case(
                app,
                workflow_id=workflow_id,
                version_id=version_id,
                definition=definition,
                triggering_case_id=triggering_case_id,
                sibling_case_id=sibling_id,
                draft=draft,
                catalog=resolved_catalog,
            )
            if entry is not None:
                created.append(entry)
        except HTTPException as exc:
            if exc.status_code == 409:
                log.warning(
                    "Skipped sibling Case sync due to concurrent lifecycle conflict",
                    workflow_id=workflow_id,
                    version_id=version_id,
                    case_id=sibling_id,
                    detail=exc.detail,
                )
                continue
            raise
        except Exception as exc:
            log.warning(
                "Failed to auto-sync sibling Case run",
                workflow_id=workflow_id,
                version_id=version_id,
                case_id=sibling_id,
                error=str(exc),
            )
    return created


async def _sync_one_sibling_case(
    app,
    *,
    workflow_id: str,
    version_id: str,
    definition: WorkflowGraph,
    triggering_case_id: str,
    sibling_case_id: str,
    draft,
    catalog: list[dict] | None,
) -> dict | None:
    """Atomically create one sibling Case's synced Run on ``version_id``."""
    # Pre-check outside write lock to avoid unnecessary writer contention.
    async with app.state.db.read() as conn:
        async with conn.execute(
            "SELECT 1 FROM case_attempts WHERE workflow_id=? AND case_id=? AND version_id=? LIMIT 1",
            (workflow_id, sibling_case_id, version_id),
        ) as cur:
            if await cur.fetchone() is not None:
                return None
        async with conn.execute(
            "SELECT 1 FROM case_attempts WHERE workflow_id=? AND case_id=? "
            "AND state IN ('queued','running','recovering') LIMIT 1",
            (workflow_id, sibling_case_id),
        ) as cur:
            if await cur.fetchone() is not None:
                return None
        cases_now = {
            row["case_id"]: row
            for row in await _load_all_cases_for_sync(conn, app, workflow_id, draft)
        }
        case_row = cases_now.get(sibling_case_id)
        if case_row is None:
            return None
        revision = str(case_row["revision"])
        values = _extract_case_values(case_row, definition, draft)
        parent_row = await find_latest_case_parent(
            conn,
            workflow_id=workflow_id,
            case_id=sibling_case_id,
            version_id=version_id,
            revision=revision,
        )

    # Build Case-isolated graph off the event loop (CPU only, no RPCs).
    synced_graph = await to_thread.run_sync(
        lambda: _prepare_synced_case_graph(
            definition,
            values,
            catalog,
            triggering_case_id=triggering_case_id,
            version_id=version_id,
            parent_row=parent_row,
        )
    )
    graph_json = await to_thread.run_sync(lambda: synced_graph.model_dump_json(exclude_none=True))

    attempt_id = str(uuid.uuid4())
    snapshot_id = str(uuid.uuid4())
    sync_batch_id = f"sync:{version_id[:16]}:{sibling_case_id}"

    async def write(conn):
        # Re-verify idempotency, concurrency, Case revision, and parent validity
        # inside the serialized write transaction.
        async with conn.execute(
            "SELECT 1 FROM case_attempts WHERE workflow_id=? AND case_id=? AND version_id=? LIMIT 1",
            (workflow_id, sibling_case_id, version_id),
        ) as cur:
            if await cur.fetchone() is not None:
                return None
        async with conn.execute(
            "SELECT 1 FROM case_attempts WHERE workflow_id=? AND case_id=? "
            "AND state IN ('queued','running','recovering') LIMIT 1",
            (workflow_id, sibling_case_id),
        ) as cur:
            if await cur.fetchone() is not None:
                return None
        async with conn.execute(
            "SELECT 1 FROM case_versions WHERE workflow_id=? AND version_id=?",
            (workflow_id, version_id),
        ) as cur:
            if await cur.fetchone() is None:
                return None

        fresh_cases = {
            row["case_id"]: row
            for row in await _load_all_cases_for_sync(conn, app, workflow_id, draft)
        }
        fresh_case = fresh_cases.get(sibling_case_id)
        if fresh_case is None or str(fresh_case["revision"]) != revision:
            return None

        tx_parent = await find_latest_case_parent(
            conn,
            workflow_id=workflow_id,
            case_id=sibling_case_id,
            version_id=version_id,
            revision=revision,
        )
        retained = await compute_retained_members(
            conn,
            app,
            workflow_id=workflow_id,
            case_id=sibling_case_id,
            current_version_id=version_id,
            current_graph=definition,
            prepared_graph=synced_graph,
            revision=revision,
            parent_row=tx_parent,
            target=None,
        )
        parent_snap_id = tx_parent.snapshot_id if (tx_parent and retained) else None
        parent_ver_id = tx_parent.version_id if (tx_parent and retained) else None

        recorded_retained_shas: dict[str, str | None] = {}
        if retained:
            ret_job_ids = [job_id for job_id, _, _ in retained.values()]
            placeholders = ",".join("?" for _ in ret_job_ids)
            async with conn.execute(
                f"SELECT job_id, record_json FROM job_code_identities WHERE job_id IN ({placeholders})",
                ret_job_ids,
            ) as cur:
                for jid, rec_json in await cur.fetchall():
                    recorded_retained_shas[jid] = parse_code_identity_sha256(rec_json)

        tx_graph_json = graph_json
        version_pinned = (definition.execution or {}).get("pinned_upstream_identities")
        pinned_nodes_meta = (
            version_pinned.get("nodes")
            if isinstance(version_pinned, dict) and isinstance(version_pinned.get("nodes"), dict)
            else None
        )
        if pinned_nodes_meta is not None or retained:
            scoped_graph = synced_graph.model_copy(deep=True)
            scoped_exec = dict(scoped_graph.execution or {})
            pinned_node_ids = set(pinned_nodes_meta or ())
            # Never fabricate code_evidence="recorded" on a synced snapshot for
            # unverified retained jobs (missing/mismatched job_code_identities)
            # or pinned nodes that this sibling Case did not inherit.
            for snode in scoped_graph.nodes:
                if snode.kind != "algorithm" or snode.code_identity is None:
                    continue
                if snode.id in retained:
                    expected_sha = (snode.code_identity or {}).get("sha256")
                    rec_sha = recorded_retained_shas.get(retained[snode.id][0])
                    if not expected_sha or rec_sha != expected_sha:
                        snode.code_identity = None
                elif snode.id in pinned_node_ids:
                    snode.code_identity = None
            if pinned_nodes_meta is not None:
                scoped_nodes = {}
                for nid, meta in pinned_nodes_meta.items():
                    if nid not in retained:
                        continue
                    job_id, origin_snap, origin_ver = retained[nid]
                    expected_pinned_sha = meta.get("pinned_code_sha256")
                    if (
                        not expected_pinned_sha
                        or recorded_retained_shas.get(job_id) != expected_pinned_sha
                    ):
                        continue
                    scoped_nodes[nid] = {
                        **copy.deepcopy(meta),
                        "live_code_sha256": None,
                        "code_drifted": False,
                        "live_code_status": "unverified",
                        "source_job_id": job_id,
                        "source_snapshot_id": parent_snap_id,
                        "source_version_id": parent_ver_id,
                        "origin_snapshot_id": origin_snap,
                        "origin_version_id": origin_ver,
                    }
                if scoped_nodes:
                    scoped_exec["pinned_upstream_identities"] = {
                        "base_version_id": parent_ver_id or version_pinned.get("base_version_id"),
                        "version_base_version_id": version_pinned.get("base_version_id"),
                        "case_id": sibling_case_id,
                        "source_snapshot_id": parent_snap_id,
                        "nodes": scoped_nodes,
                    }
                else:
                    scoped_exec.pop("pinned_upstream_identities", None)
                scoped_graph.execution = scoped_exec
            tx_graph_json = scoped_graph.model_dump_json(exclude_none=True)

        if retained:
            job_ids = [job_id for job_id, _, _ in retained.values()]
            await validate_job_references(conn, job_ids)
            placeholders = ",".join("?" for _ in job_ids)
            async with conn.execute(
                f"SELECT handle_id FROM handles WHERE job_id IN ({placeholders}) AND deleted_ts IS NULL",
                job_ids,
            ) as cur:
                handle_ids = [r[0] for r in await cur.fetchall()]
            if handle_ids:
                await validate_input_references(conn, handle_ids)

        now = time.time()
        await conn.execute(
            "INSERT INTO snapshots (snapshot_id, workflow_id, graph_json, created_ts, parent_snapshot_id, case_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (snapshot_id, workflow_id, tx_graph_json, now, parent_snap_id, sibling_case_id),
        )
        await conn.execute(
            "INSERT INTO case_attempts (attempt_id, workflow_id, case_id, version_id, batch_id, "
            "case_revision, values_json, snapshot_id, state, created_ts, mode, target_node_id, snapshot_published) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, 'sync', NULL, 1)",
            (
                attempt_id,
                workflow_id,
                sibling_case_id,
                version_id,
                sync_batch_id,
                revision,
                json.dumps(values),
                snapshot_id,
                now,
            ),
        )
        if retained:
            await conn.executemany(
                "INSERT INTO snapshot_jobs (snapshot_id, job_id, graph_node_id) VALUES (?, ?, ?)",
                [(snapshot_id, job_id, node_id) for node_id, (job_id, _, _) in retained.items()],
            )
            inheritance_rows = build_case_inheritance_rows(
                workflow_id=workflow_id,
                case_id=sibling_case_id,
                version_id=version_id,
                parent_snapshot_id=parent_snap_id,
                parent_version_id=parent_ver_id,
                revision=revision,
                retained=retained,
                is_sync=True,
            )
            await conn.executemany(
                "INSERT INTO case_inherited_nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [(snapshot_id, *row) for row in inheritance_rows],
            )
        return {
            "case_id": sibling_case_id,
            "attempt_id": attempt_id,
            "snapshot_id": snapshot_id,
            "version_id": version_id,
            "inherited_nodes": len(retained),
        }

    result = await app.state.db.write(write)
    if result is not None:
        hub = getattr(app.state, "hub", None)
        if hub is not None and hasattr(hub, "case_snapshots"):
            hub.case_snapshots[result["snapshot_id"]] = sibling_case_id
    return result
