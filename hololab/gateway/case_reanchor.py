"""Operator-only, auditable, atomic append-only multi-source Case version re-anchoring.

Creates a new shared ``case_versions`` head (append-only) and per-Case synced
snapshots by verifying every inherited node against its exact source snapshot,
cryptographic inheritance lineage, recorded ``job_code_identities``, effective
parameters, non-deleted output handles, and (by default) live node handle
liveness. Never mutates or deletes prior versions, snapshots, jobs, or handles,
and never resurrects cleaned/deleted/missing handles.
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
import uuid
from typing import Any

from anyio import to_thread
from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr

from hololab.constants import is_constant
from hololab.gateway import artifacts as art
from hololab.gateway.artifact_lifecycle import (
    ArtifactIndex,
    validate_input_references,
    validate_job_references,
)
from hololab.gateway.case_fork_sync import (
    _effective_node_params,
    _parse_values_json,
    _prepare_synced_case_graph,
    expected_nodes_map,
    manual_fork_witness,
)
from hololab.gateway.case_lineage import parse_code_identity_sha256
from hololab.gateway.conditional import (
    downstream_closures_within_branches,
    is_unselected_if_input_edge,
    resolve_effective_source,
    resolve_graph_routing,
)
from hololab.gateway.handles import HandleBook
from hololab.gateway.preparation import digest
from hololab.gateway.run_adoption import require_operator
from hololab.gateway.snapshot_delete import _build_impact
from hololab.gateway.workflows import (
    WorkflowGraph,
    draft_graph,
    is_task_node,
    topological_order,
)
from hololab.logging import get_logger
from hololab.package_identity import package_key

log = get_logger("gateway.case_reanchor")

REANCHOR_KIND = "operator_multi_source_reanchor"
REANCHOR_HANDLE_CHECK_TIMEOUT_S = 30.0
REANCHOR_HANDLE_CHECK_CHUNK_SIZE = 256


class SourceSnapshotRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    snapshot_id: StrictStr = Field(min_length=1)
    version_id: StrictStr = Field(min_length=1)


class CaseReanchorSourceSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_id: StrictStr = Field(min_length=1)
    expected_case_revision: StrictInt | StrictStr
    sources: list[SourceSnapshotRef] = Field(min_length=1, max_length=16)
    node_source_overrides: dict[StrictStr, StrictStr] = Field(default_factory=dict)


class CaseVersionReanchorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: uuid.UUID
    expected_head_version_id: StrictStr = Field(min_length=1)
    expected_draft_updated_ts: float
    target_graph_version_id: StrictStr = Field(min_length=1)
    pin_source_version_id: StrictStr = Field(min_length=1)
    case_sources: list[CaseReanchorSourceSpec] = Field(min_length=1, max_length=200)
    verify_handles_on_node: StrictBool = True
    allow_partial_reanchor: StrictBool = False
    dry_run: StrictBool = True


class CaseVersionRollbackReanchorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: uuid.UUID
    dry_run: StrictBool = True


def _request_fingerprint(kind: str, workflow_id: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(f"{kind}:{workflow_id}:{canonical}".encode()).hexdigest()


async def _fetch(conn, sql: str, args=()):
    async with conn.execute(sql, args) as cur:
        return await cur.fetchall()


async def _latest_case_version_id(conn, workflow_id: str) -> str | None:
    rows = await _fetch(
        conn,
        "SELECT version_id FROM case_versions WHERE workflow_id=? "
        "ORDER BY created_ts DESC, version_id DESC LIMIT 1",
        (workflow_id,),
    )
    return rows[0][0] if rows else None


async def _check_idempotency(conn, submission_key: str, fingerprint: str) -> dict[str, Any] | None:
    rows = await _fetch(
        conn,
        "SELECT request_fingerprint, response_json FROM execution_submissions WHERE request_id=?",
        (submission_key,),
    )
    if not rows:
        return None
    saved_fp, saved_resp = rows[0]
    if saved_fp != fingerprint:
        raise HTTPException(
            409, "request_id was already used with a different reanchor/rollback payload"
        )
    if not saved_resp:
        raise HTTPException(409, "request_id is pending or interrupted; inspect history first")
    return json.loads(saved_resp)


def _canonical_graph_topology_digest(graph: WorkflowGraph) -> str:
    """Order-independent structural/param/wiring digest for draft vs target_graph check."""
    d = draft_graph(graph).model_dump(
        mode="json",
        exclude={"execution", "variable_values", "case_preview_nodes"},
    )
    nodes = []
    for n in d.get("nodes", ()):
        if n.get("kind") in ("view", "comment"):
            continue
        item = {
            k: v
            for k, v in n.items()
            if k not in ("position", "preview_open", "comment", "code_identity", "assigned_node_id")
        }
        nodes.append(item)
    nodes.sort(key=lambda x: x["id"])
    node_ids = {n["id"] for n in nodes}
    edges = sorted(
        (e["source"], e.get("sourceHandle"), e["target"], e.get("targetHandle"))
        for e in d.get("edges", ())
        if e["source"] in node_ids and e["target"] in node_ids
    )
    return digest({"nodes": nodes, "edges": edges, "variables": d.get("variables", {})})


def _node_structurally_compatible(
    cur_node, old_node, cur_graph: WorkflowGraph, old_graph: WorkflowGraph
) -> bool:
    from hololab.gateway.portals import semantic_incoming_edge_tuple
    from hololab.gateway.preparation import semantic_node

    if cur_node.kind != "algorithm" or old_node.kind != "algorithm":
        return False
    if (
        cur_node.algorithm_name != old_node.algorithm_name
        or cur_node.algorithm_version != old_node.algorithm_version
        or cur_node.device != old_node.device
    ):
        return False
    if (cur_node.param_bindings or {}) != (old_node.param_bindings or {}):
        return False
    if (
        cur_node.assigned_node_id is not None
        and old_node.assigned_node_id is not None
        and cur_node.assigned_node_id != old_node.assigned_node_id
    ):
        return False
    cur_cmp = (
        cur_node.model_copy(update={"assigned_node_id": old_node.assigned_node_id})
        if cur_node.assigned_node_id is None
        else cur_node
    )
    if digest(semantic_node(cur_cmp)) != digest(semantic_node(old_node)):
        return False

    def _in_edges(graph: WorkflowGraph, nid: str) -> list[tuple]:
        nmap = {n.id: n for n in graph.nodes}
        return sorted(
            semantic_incoming_edge_tuple(graph, e, node_by_id=nmap)
            for e in graph.edges
            if e.target == nid
        )

    return _in_edges(cur_graph, cur_node.id) == _in_edges(old_graph, old_node.id)


async def reanchor_case_version(
    workflow_id: str,
    body: CaseVersionReanchorRequest,
    request: Request,
) -> dict[str, Any]:
    """Verify multi-source lineage and atomically append a re-anchored Case version."""
    require_operator(request)
    app = request.app

    from hololab.gateway import cases as cases_mod
    from hololab.gateway.case_fork_sync import (
        find_latest_case_parent,
        load_case_version_graph,
    )
    from hololab.gateway.case_node_run import load_parent_members

    draft = await cases_mod.draft_for(app, workflow_id)
    if draft.updated_ts != body.expected_draft_updated_ts:
        raise HTTPException(
            409, "Workflow draft changed since inspection; refresh expected_draft_updated_ts"
        )

    submission_key = f"reanchor:{workflow_id}:{body.request_id}"
    fp_payload = body.model_dump(mode="json", exclude={"dry_run"})
    fingerprint = _request_fingerprint("reanchor", workflow_id, fp_payload)

    if not body.dry_run:
        async with app.state.db.read() as conn:
            cached = await _check_idempotency(conn, submission_key, fingerprint)
            if cached is not None:
                return cached

    # Phase 1: Read-only survey & verification (no write locks held during reads/RPCs).
    async with app.state.db.read() as conn:
        head_vid = await _latest_case_version_id(conn, workflow_id)
        if head_vid != body.expected_head_version_id:
            raise HTTPException(
                409,
                f"Workflow head version changed (expected {body.expected_head_version_id}, "
                f"actual {head_vid})",
            )

        active_attempts = await _fetch(
            conn,
            "SELECT attempt_id, case_id, state FROM case_attempts "
            "WHERE workflow_id=? AND state IN ('queued','running','recovering') LIMIT 1",
            (workflow_id,),
        )
        if active_attempts:
            raise HTTPException(
                409,
                f"Workflow has active Case attempt {active_attempts[0][0]} "
                f"(case={active_attempts[0][1]}, state={active_attempts[0][2]})",
            )
        live_jobs = await _fetch(
            conn,
            "SELECT job_id, state FROM jobs "
            "WHERE workflow_id=? AND state IN ('pending','assigned','running','orphaned') LIMIT 1",
            (workflow_id,),
        )
        if live_jobs:
            raise HTTPException(
                409,
                f"Workflow has live job {live_jobs[0][0]} (state={live_jobs[0][1]})",
            )

        target_graph = await load_case_version_graph(
            conn, app, workflow_id, body.target_graph_version_id
        )
        if target_graph is None:
            raise HTTPException(
                404, f"target_graph_version_id {body.target_graph_version_id!r} not found"
            )
        if _canonical_graph_topology_digest(draft.graph) != _canonical_graph_topology_digest(
            target_graph
        ):
            raise HTTPException(
                409,
                f"Workflow draft topology/params drifted from target_graph_version_id "
                f"{body.target_graph_version_id!r}",
            )
        pin_source_graph = await load_case_version_graph(
            conn, app, workflow_id, body.pin_source_version_id
        )
        if pin_source_graph is None:
            raise HTTPException(
                404, f"pin_source_version_id {body.pin_source_version_id!r} not found"
            )

        all_cases = {
            row["case_id"]: row
            for row in await cases_mod.case_rows(conn, workflow_id, include_archived=True)
        }
        active_case_ids = {cid for cid, row in all_cases.items() if row["archived_ts"] is None}
        spec_by_case: dict[str, CaseReanchorSourceSpec] = {}
        for spec in body.case_sources:
            if spec.case_id in spec_by_case:
                raise HTTPException(422, f"Duplicate case_id {spec.case_id!r} in case_sources")
            if spec.case_id not in all_cases:
                raise HTTPException(404, f"Case {spec.case_id!r} not found")
            if all_cases[spec.case_id]["archived_ts"] is not None:
                raise HTTPException(409, f"Archived Case {spec.case_id!r} cannot be re-anchored")
            if str(all_cases[spec.case_id]["revision"]) != str(spec.expected_case_revision):
                raise HTTPException(
                    409,
                    f"Case {spec.case_id!r} revision changed "
                    f"(expected {spec.expected_case_revision}, actual {all_cases[spec.case_id]['revision']})",
                )
            spec_by_case[spec.case_id] = spec

        missing_cases = sorted(active_case_ids - spec_by_case.keys())
        if missing_cases:
            raise HTTPException(
                422,
                f"case_sources must explicitly cover every active Case; missing: {', '.join(missing_cases)}",
            )

        # Build candidate v_new definition from target_graph, backfilling ONLY
        # structurally identical retired/pinned identities from pin_source_graph.
        candidate_def = target_graph.model_copy(deep=True)
        candidate_def.variable_values = {}
        pin_nodes_map = {n.id: n for n in pin_source_graph.nodes}
        pin_source_pinned = (
            (pin_source_graph.execution or {}).get("pinned_upstream_identities") or {}
        ).get("nodes")
        pin_source_pinned_ids = (
            set(pin_source_pinned.keys()) if isinstance(pin_source_pinned, dict) else set()
        )
        recipe_expected_hashes = {
            package_key(dep["name"], dep["version"]): dep["hash"]
            for dep in (candidate_def.recipe_dependencies or [])
            if isinstance(dep, dict) and dep.get("name") and dep.get("version") and dep.get("hash")
        }

        backfilled_nodes: dict[str, dict[str, Any]] = {}
        for node in candidate_def.nodes:
            if node.kind != "algorithm":
                continue
            cur_sha = (node.code_identity or {}).get("sha256")
            old_node = pin_nodes_map.get(node.id)
            if old_node is None:
                continue
            old_sha = (old_node.code_identity or {}).get("sha256")
            if not isinstance(old_sha, str) or not old_sha:
                continue
            needs_pin = (not cur_sha) or (cur_sha != old_sha) or (node.id in pin_source_pinned_ids)
            if not needs_pin:
                continue
            if not _node_structurally_compatible(node, old_node, candidate_def, pin_source_graph):
                continue
            dep_hash = recipe_expected_hashes.get(
                package_key(node.algorithm_name, node.algorithm_version)
            )
            if dep_hash and old_sha != dep_hash:
                continue
            if (not cur_sha) or (cur_sha != old_sha):
                # Only pin over an unexecuted drifted/retired SHA; if a Case's
                # selected source actually ran under cur_sha, job_code_identities
                # verification below fails closed rather than mixing SHAs.
                node.code_identity = copy.deepcopy(old_node.code_identity)
                if node.assigned_node_id is None:
                    node.assigned_node_id = old_node.assigned_node_id
            backfilled_nodes[node.id] = {
                "algorithm_name": node.algorithm_name,
                "algorithm_version": node.algorithm_version,
                "pinned_code_sha256": old_sha,
            }

        cand_expected = expected_nodes_map(candidate_def)
        cand_nodes_map = {n.id: n for n in candidate_def.nodes}

        # Pre-load source version graphs.
        source_version_ids = {src.version_id for spec in body.case_sources for src in spec.sources}
        source_graphs: dict[str, WorkflowGraph] = {}
        for svid in source_version_ids:
            sg = await load_case_version_graph(conn, app, workflow_id, svid)
            if sg is None:
                raise HTTPException(404, f"Source version {svid!r} not found")
            source_graphs[svid] = sg

        # Per-Case multi-source member verification.
        case_plans: dict[str, dict[str, Any]] = {}
        all_handles_to_stat: dict[str, Any] = {}  # handle_id -> Handle

        for cid in sorted(active_case_ids):
            spec = spec_by_case[cid]
            case_row = all_cases[cid]
            revision = str(case_row["revision"])
            overrides = case_row.get("values") or {}
            c_values: dict[str, Any] = {}
            for name, decl in candidate_def.variables.items():
                key = cases_mod.case_variable_key(name, decl)
                if key in overrides:
                    c_values[name] = copy.deepcopy(overrides[key])

            latest_parent = await find_latest_case_parent(
                conn,
                workflow_id=workflow_id,
                case_id=cid,
                version_id="__reanchor_parent_probe__",
                revision=revision,
            )

            # Node -> list of (job_id, orig_snap, orig_ver, src_snap, src_ver)
            candidates_by_node: dict[str, list[tuple[str, str, str, str, str]]] = {}
            rejected_nodes: dict[str, str] = {}
            seen_sources: set[str] = set()

            for src in spec.sources:
                if src.snapshot_id in seen_sources:
                    raise HTTPException(
                        422, f"Duplicate source snapshot {src.snapshot_id!r} for Case {cid!r}"
                    )
                seen_sources.add(src.snapshot_id)

                att_rows = await _fetch(
                    conn,
                    """
                    SELECT a.mode, a.target_node_id, a.case_revision, a.lineage_revision,
                           a.snapshot_published
                    FROM case_attempt_revisions a
                    JOIN snapshots s ON s.snapshot_id = a.snapshot_id
                    WHERE a.workflow_id=? AND a.case_id=? AND a.version_id=? AND a.snapshot_id=?
                      AND s.workflow_id=? AND s.case_id=?
                    ORDER BY a.created_ts DESC, a.attempt_id DESC
                    LIMIT 1
                    """,
                    (workflow_id, cid, src.version_id, src.snapshot_id, workflow_id, cid),
                )
                if not att_rows:
                    raise HTTPException(
                        404,
                        f"Source snapshot {src.snapshot_id!r} on version {src.version_id!r} "
                        f"not found for Case {cid!r}",
                    )
                s_mode, s_target, s_rev, s_lin_rev, s_pub = att_rows[0]
                if s_target is not None and not s_pub:
                    raise HTTPException(409, f"Source snapshot {src.snapshot_id!r} is unpublished")

                s_revs = {r for r in (s_rev, s_lin_rev, revision) if isinstance(r, str) and r != ""}
                members = await load_parent_members(
                    conn,
                    workflow_id=workflow_id,
                    case_id=cid,
                    version=src.version_id,
                    parent=src.snapshot_id,
                    parent_mode=s_mode,
                    parent_target_node_id=s_target,
                    parent_revisions=s_revs,
                    expected_nodes=expected_nodes_map(source_graphs[src.version_id]),
                )
                for nid, (jid, orig_snap, orig_ver, ok) in members.items():
                    if nid not in cand_nodes_map:
                        continue
                    if not ok or not orig_ver:
                        rejected_nodes.setdefault(
                            nid,
                            f"failed provenance/integrity check in source snapshot {src.snapshot_id}",
                        )
                        continue
                    candidates_by_node.setdefault(nid, []).append(
                        (jid, orig_snap, orig_ver, src.snapshot_id, src.version_id)
                    )

            # Resolve multi-source selections (fail-closed on conflicting job_ids).
            selected_by_node: dict[str, tuple[str, str, str, str, str]] = {}
            for nid, entries in candidates_by_node.items():
                unique_jids = {e[0] for e in entries}
                if len(unique_jids) == 1:
                    override_sid = spec.node_source_overrides.get(nid)
                    if override_sid:
                        match = next((e for e in entries if e[3] == override_sid), None)
                        if match is None:
                            raise HTTPException(
                                422,
                                f"node_source_overrides[{nid!r}]={override_sid!r} not in verified sources",
                            )
                        selected_by_node[nid] = match
                    else:
                        selected_by_node[nid] = entries[0]
                else:
                    override_sid = spec.node_source_overrides.get(nid)
                    if not override_sid:
                        raise HTTPException(
                            409,
                            f"Conflicting job_ids for Case {cid!r} node {nid!r} across sources; "
                            "specify node_source_overrides explicitly",
                        )
                    match = next((e for e in entries if e[3] == override_sid), None)
                    if match is None:
                        raise HTTPException(
                            422,
                            f"node_source_overrides[{nid!r}]={override_sid!r} did not provide a valid job",
                        )
                    selected_by_node[nid] = match

            # Verify code identity, params, input handles, non-deleted handles (including fan-out shards), and refs.
            job_ids = sorted({v[0] for v in selected_by_node.values()})
            rec_shas: dict[str, str | None] = {}
            rec_params: dict[str, dict | None] = {}
            rec_inputs: dict[str, dict[str, Any]] = {}
            rec_job_meta: dict[str, dict[str, Any]] = {}
            family_handles: dict[str, list[Any]] = {}  # top_job_id -> list[Handle]
            deleted_family_jobs: set[str] = set()
            fanout_expected_children: dict[str, list[str]] = {}  # top_job_id -> sorted shard eids
            fanout_errors: dict[str, str] = {}

            if job_ids:
                ph = ",".join("?" for _ in job_ids)
                for jid, rec_json in await _fetch(
                    conn,
                    f"SELECT job_id, record_json FROM job_code_identities WHERE job_id IN ({ph})",
                    tuple(job_ids),
                ):
                    rec_shas[jid] = parse_code_identity_sha256(rec_json)
                for jid, raw_params, raw_inputs, alg_name, alg_ver, exp_shards in await _fetch(
                    conn,
                    f"SELECT job_id, params_json, input_handles_json, algorithm_name, "
                    f"algorithm_version, expected_shards FROM jobs WHERE job_id IN ({ph})",
                    tuple(job_ids),
                ):
                    rec_params[jid] = _parse_values_json(raw_params)
                    rec_inputs[jid] = _parse_values_json(raw_inputs) or {}
                    rec_job_meta[jid] = {
                        "algorithm_name": alg_name,
                        "algorithm_version": alg_ver,
                        "expected_shards": exp_shards,
                    }

                # Load all child shard jobs so cleaned/missing/incomplete shard jobs and handles are caught.
                child_to_parent: dict[str, str] = {}
                children_by_parent: dict[str, list[tuple[str, str, str | None, str | None]]] = {}
                for child_jid, parent_jid, c_state, c_eid, c_eids_json in await _fetch(
                    conn,
                    f"SELECT job_id, parent_job_id, state, shard_element_id, shard_element_ids_json "
                    f"FROM jobs WHERE parent_job_id IN ({ph})",
                    tuple(job_ids),
                ):
                    child_to_parent[child_jid] = parent_jid
                    children_by_parent.setdefault(parent_jid, []).append(
                        (child_jid, c_state, c_eid, c_eids_json)
                    )

                all_family_jids = sorted(set(job_ids) | set(child_to_parent.keys()))
                ph_all = ",".join("?" for _ in all_family_jids)
                child_output_handle_jobs: set[str] = set()
                for row in await _fetch(
                    conn,
                    f"SELECT {HandleBook._COLS} FROM handles WHERE job_id IN ({ph_all})",
                    tuple(all_family_jids),
                ):
                    h = HandleBook._row_to_handle(row)
                    top_jid = child_to_parent.get(h.job_id, h.job_id)
                    if h.deleted_ts is not None:
                        deleted_family_jobs.add(top_jid)
                    else:
                        family_handles.setdefault(top_jid, []).append(h)
                        if h.job_id in child_to_parent and h.output_port_name is not None:
                            child_output_handle_jobs.add(h.job_id)

                # Validate fan-out shard completeness in DB for every fan-out parent job
                # (including catching orphan child shards when parent expected_shards is missing/0).
                for jid, meta in rec_job_meta.items():
                    exp_shards = meta.get("expected_shards")
                    kids = children_by_parent.get(jid, [])
                    if (exp_shards is not None and exp_shards > 0) or kids:
                        if exp_shards is None or exp_shards <= 0:
                            fanout_errors[jid] = (
                                f"fan-out has {len(kids)} child shard(s) but parent "
                                f"expected_shards={exp_shards!r}"
                            )
                            continue
                        bad_state = [c for c in kids if c[1] != "done"]
                        if bad_state:
                            fanout_errors[jid] = (
                                f"fan-out has {len(bad_state)} non-done child shard(s) "
                                f"(e.g. {bad_state[0][0]}={bad_state[0][1]})"
                            )
                            continue
                        covered_eids: set[str] = set()
                        missing_h_kids: list[str] = []
                        for c_jid, _c_state, c_eid, c_eids_json in kids:
                            if c_jid not in child_output_handle_jobs:
                                missing_h_kids.append(c_jid)
                            if c_eids_json:
                                try:
                                    parsed_eids = json.loads(c_eids_json)
                                    if isinstance(parsed_eids, list):
                                        covered_eids.update(
                                            str(x) for x in parsed_eids if isinstance(x, str) and x
                                        )
                                except ValueError:
                                    pass
                            elif isinstance(c_eid, str) and c_eid:
                                covered_eids.add(c_eid)
                        if len(covered_eids) != exp_shards:
                            fanout_errors[jid] = (
                                f"fan-out shard count mismatch: {len(covered_eids)} done "
                                f"shard element(s) vs expected_shards={exp_shards}"
                            )
                            continue
                        if missing_h_kids:
                            fanout_errors[jid] = (
                                f"fan-out child shard(s) missing intact output handles: "
                                f"{missing_h_kids[0]}"
                            )
                            continue
                        fanout_expected_children[jid] = sorted(covered_eids)

            db_verified: dict[str, tuple[str, str, str, str, str]] = {}
            for nid, entry in selected_by_node.items():
                jid, orig_snap, orig_ver, src_snap, src_ver = entry
                if jid in deleted_family_jobs:
                    rejected_nodes[nid] = (
                        "one or more handles (or shard handles) already deleted/cleaned"
                    )
                    continue
                if jid in fanout_errors:
                    rejected_nodes[nid] = fanout_errors[jid]
                    continue
                top_out_handles = [
                    h
                    for h in family_handles.get(jid, ())
                    if h.job_id == jid and h.output_port_name is not None
                ]
                if not top_out_handles:
                    rejected_nodes[nid] = "no intact output handles"
                    continue
                exp = cand_expected.get(nid)
                if exp is not None:
                    if not exp.code_sha256:
                        rejected_nodes[nid] = "target version has no code_identity.sha256"
                        continue
                    if rec_shas.get(jid) != exp.code_sha256:
                        rejected_nodes[nid] = (
                            f"job_code_identities mismatch (recorded={rec_shas.get(jid)}, "
                            f"expected={exp.code_sha256})"
                        )
                        continue
                frozen_params = rec_params.get(jid)
                if frozen_params:
                    cur_eff = _effective_node_params(cand_nodes_map[nid], candidate_def, c_values)
                    if any(
                        p in frozen_params and digest(frozen_params.get(p)) != digest(val)
                        for p, val in cur_eff.items()
                    ):
                        rejected_nodes[nid] = (
                            "recorded job params differ from current Case effective params"
                        )
                        continue
                try:
                    await validate_job_references(conn, [jid])
                    all_hids = [h.handle_id for h in family_handles.get(jid, ())]
                    if all_hids:
                        await validate_input_references(conn, all_hids)
                except HTTPException as exc:
                    rejected_nodes[nid] = f"artifact lifecycle fence: {exc.detail}"
                    continue

                db_verified[nid] = entry
                for h in family_handles.get(jid, ()):
                    all_handles_to_stat[h.handle_id] = h

            case_plans[cid] = {
                "case_row": case_row,
                "revision": revision,
                "values": c_values,
                "latest_parent": latest_parent,
                "db_verified": db_verified,
                "rejected_nodes": rejected_nodes,
                "family_handles": family_handles,
                "rec_shas": rec_shas,
                "rec_inputs": rec_inputs,
                "rec_params": rec_params,
                "rec_job_meta": rec_job_meta,
                "fanout_expected_children": fanout_expected_children,
            }

    # Resolve pack catalog off-lock once (used both for Phase 1b handle content contract
    # metadata and Phase 1d snapshot graph preparation).
    resolved_catalog = None
    registry = getattr(app.state, "registry", None)
    if registry is not None:
        try:
            from hololab.gateway.preparation import async_catalog_for_graph

            resolved_catalog = await async_catalog_for_graph(registry, candidate_def)
        except Exception:
            resolved_catalog = None

    catalog_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    if isinstance(resolved_catalog, list):
        for entry in resolved_catalog:
            if isinstance(entry, dict) and entry.get("name") and entry.get("version"):
                catalog_by_key[(str(entry["name"]), str(entry["version"]))] = entry

    def _resolve_node_output_depth(
        nid: str,
        port_name: str | None,
        plan: dict[str, Any],
        *,
        is_child_shard: bool,
        c_graph: WorkflowGraph | None = None,
        c_routing: Any = None,
        c_nodes_map: dict[str, Any] | None = None,
        visited: set[tuple[str, str | None]] | None = None,
    ) -> int:
        if not port_name:
            return 0
        seen = visited or set()
        if (nid, port_name) in seen:
            return 0
        seen = seen | {(nid, port_name)}
        active_graph = c_graph if c_graph is not None else candidate_def
        active_nodes = c_nodes_map if c_nodes_map is not None else cand_nodes_map
        node = active_nodes.get(nid)
        if node is None or node.kind != "algorithm":
            return 0
        entry = plan["db_verified"].get(nid)
        jid = entry[0] if entry else None
        jmeta = plan["rec_job_meta"].get(jid, {}) if jid else {}
        alg_name = jmeta.get("algorithm_name") or node.algorithm_name
        alg_ver = jmeta.get("algorithm_version") or node.algorithm_version
        pack_spec = catalog_by_key.get((str(alg_name), str(alg_ver)))
        out_spec = (
            (pack_spec.get("outputs") or {}).get(port_name) if isinstance(pack_spec, dict) else None
        )
        depth = 0
        if isinstance(out_spec, dict):
            from_in = out_spec.get("dim_labels_from_input")
            if isinstance(from_in, str) and from_in:
                in_edge = None
                for e in active_graph.edges:
                    if e.target == nid and e.targetHandle == from_in:
                        if c_routing is not None and is_unselected_if_input_edge(
                            active_graph, c_routing, e, node_by_id=active_nodes
                        ):
                            continue
                        in_edge = e
                        break
                if in_edge is not None:
                    eff = (
                        resolve_effective_source(
                            active_graph, c_routing, in_edge.source, in_edge.sourceHandle
                        )
                        if c_routing is not None
                        else (in_edge.source, in_edge.sourceHandle)
                    )
                    if eff is not None:
                        up_depth = _resolve_node_output_depth(
                            eff[0],
                            eff[1],
                            plan,
                            is_child_shard=False,
                            c_graph=active_graph,
                            c_routing=c_routing,
                            c_nodes_map=active_nodes,
                            visited=seen,
                        )
                        drop = int(out_spec.get("dim_labels_drop_outer") or 0)
                        depth = max(0, up_depth - drop)
            elif out_spec.get("arrayed"):
                dim_labels = out_spec.get("dim_labels") or []
                from_param = out_spec.get("dim_labels_from")
                fparams = (plan["rec_params"].get(jid) or {}) if jid else {}
                if isinstance(from_param, str) and isinstance(fparams.get(from_param), list):
                    depth = len(fparams[from_param])
                else:
                    depth = max(1, len(dim_labels))
        # A fan-out parent aggregate wraps each child shard output in 1 extra outer axis.
        if not is_child_shard and jid and jid in plan["fanout_expected_children"]:
            depth += 1
        return depth

    # Build strict per-handle content verification options for node RPC.
    handle_verify_options: dict[str, dict[str, Any]] = {}
    for _cid, plan in case_plans.items():
        p_graph = candidate_def.model_copy(deep=True)
        p_graph.variable_values = plan["values"]
        p_nodes = {n.id: n for n in p_graph.nodes}
        p_routing = resolve_graph_routing(p_graph, variable_values=plan["values"])
        for nid, entry in plan["db_verified"].items():
            jid = entry[0]
            jmeta = plan["rec_job_meta"].get(jid, {})
            alg_name = jmeta.get("algorithm_name")
            exp_children = plan["fanout_expected_children"].get(jid, [])
            for h in plan["family_handles"].get(jid, ()):
                if h.handle_id in handle_verify_options:
                    continue
                is_child = h.job_id != jid
                arr_depth = _resolve_node_output_depth(
                    nid,
                    h.output_port_name,
                    plan,
                    is_child_shard=is_child,
                    c_graph=p_graph,
                    c_routing=p_routing,
                    c_nodes_map=p_nodes,
                )
                handle_verify_options[h.handle_id] = {
                    "verify_content": True,
                    "tags": list(h.tags),
                    "array_depth": arr_depth,
                    "expected_children": list(exp_children)
                    if (not is_child and exp_children)
                    else [],
                    "expect_symlink": (not is_child and alg_name == "builtin/get-index"),
                }

    # Phase 1b: Live node handle liveness & content verification (strictly OUTSIDE DB write/mutation locks).
    handle_live_rows: dict[str, dict[str, Any]] = {}
    if body.verify_handles_on_node and all_handles_to_stat:
        by_node: dict[str, list[Any]] = {}
        for h in all_handles_to_stat.values():
            by_node.setdefault(h.node_id, []).append(h)
        for node_id, group in by_node.items():
            session = registry.get_session(node_id) if registry is not None else None
            if session is None:
                for h in group:
                    handle_live_rows[h.handle_id] = {"state": "node_offline"}
                continue
            for offset in range(0, len(group), REANCHOR_HANDLE_CHECK_CHUNK_SIZE):
                chunk = group[offset : offset + REANCHOR_HANDLE_CHECK_CHUNK_SIZE]
                chunk_opts = {
                    h.handle_id: handle_verify_options[h.handle_id]
                    for h in chunk
                    if h.handle_id in handle_verify_options
                }
                live_map = await art.check_handles_live(
                    app,
                    session,
                    chunk,
                    timeout_s=REANCHOR_HANDLE_CHECK_TIMEOUT_S,
                    item_options=chunk_opts,
                )
                for h in chunk:
                    row = live_map.get(h.handle_id)
                    handle_live_rows[h.handle_id] = (
                        dict(row) if isinstance(row, dict) else {"state": "timeout_or_missing"}
                    )

    # Phase 1c: Apply strict liveness/content verification + cross-branch input_handles_json check +
    # missing-ancestor and rejected-ancestor transitive downstream invalidation per Case.
    backing_pinned_nodes: set[str] = set()
    unavailable_liveness_handles: list[dict[str, str]] = []
    if body.verify_handles_on_node:
        unavailable_liveness_handles = [
            {"handle_id": hid, "state": str(row.get("state", "unknown"))}
            for hid, row in sorted(handle_live_rows.items())
            if row.get("state") in ("node_offline", "timeout_or_missing")
        ]

    for _cid, plan in case_plans.items():
        rejected: dict[str, str] = plan["rejected_nodes"]
        live_ok: dict[str, tuple[str, str, str, str, str]] = {}
        for nid, entry in plan["db_verified"].items():
            jid = entry[0]
            if body.verify_handles_on_node:
                bad_reason: str | None = None
                for h in plan["family_handles"].get(jid, ()):
                    row = handle_live_rows.get(h.handle_id, {"state": "unknown"})
                    st = row.get("state", "unknown")
                    c_status = row.get("content_status")
                    c_reason = row.get("content_reason")
                    if st in ("node_offline", "timeout_or_missing"):
                        bad_reason = f"handle liveness unavailable on node: {h.handle_id}={st}"
                        break
                    if c_status is not None:
                        if c_status != "verified":
                            bad_reason = (
                                f"handle content {c_status} on node: {h.handle_id} "
                                f"(state={st}, {c_reason or 'verification failed'})"
                            )
                            break
                    elif st != "alive":
                        label = "unverifiable_without_marker" if st == "incomplete" else str(st)
                        bad_reason = f"handle liveness failed on node: {h.handle_id}={label}"
                        break
                if bad_reason is not None:
                    rejected[nid] = bad_reason
                    continue
            live_ok[nid] = entry

        # Topological pass: verify every active required upstream ancestor is present
        # in live_ok AND that each inherited job's recorded input_handles_json matches
        # the selected upstream job's output handle for that port (prevents cross-branch
        # splicing and orphaned downstream nodes above missing ancestors).
        c_graph = candidate_def.model_copy(deep=True)
        c_graph.variable_values = plan["values"]
        c_nodes_map = {n.id: n for n in c_graph.nodes}
        routing = resolve_graph_routing(c_graph, variable_values=plan["values"])
        edges_by_target: dict[str, list[Any]] = {}
        for e in c_graph.edges:
            edges_by_target.setdefault(e.target, []).append(e)

        for nid in topological_order(c_graph):
            if nid not in live_ok:
                continue
            jid = live_ok[nid][0]
            job_inputs = plan["rec_inputs"].get(jid) or {}
            reason = None
            for edge in edges_by_target.get(nid, ()):
                if is_unselected_if_input_edge(c_graph, routing, edge, node_by_id=c_nodes_map):
                    continue
                resolved = resolve_effective_source(
                    c_graph, routing, edge.source, edge.sourceHandle
                )
                if resolved is None:
                    reason = (
                        f"unresolved active upstream edge {edge.source!r}->{edge.targetHandle!r}"
                    )
                    break
                real_src, real_port = resolved
                src_node = c_nodes_map.get(real_src)
                if src_node is None or not is_task_node(src_node) or is_constant(src_node):
                    continue
                if real_src not in live_ok:
                    reason = f"missing or rejected required upstream ancestor {real_src!r}"
                    break
                up_jid = live_ok[real_src][0]
                up_out_hids = {
                    h.handle_id
                    for h in plan["family_handles"].get(up_jid, ())
                    if h.job_id == up_jid and h.output_port_name == real_port
                }
                if not up_out_hids:
                    reason = (
                        f"upstream {real_src!r} produced no intact output handle on port "
                        f"{real_port!r} required by {edge.targetHandle!r}"
                    )
                    break
                rec_in = job_inputs.get(edge.targetHandle)
                if not isinstance(rec_in, str) or not rec_in.strip():
                    reason = (
                        f"missing or invalid recorded input handle on port {edge.targetHandle!r} "
                        f"(got {type(rec_in).__name__}={rec_in!r})"
                    )
                    break
                if rec_in not in up_out_hids:
                    reason = (
                        f"cross-branch input handle mismatch on port {edge.targetHandle!r}: "
                        f"job consumed {rec_in}, upstream {real_src!r}.{real_port!r} produced "
                        f"{sorted(up_out_hids)}"
                    )
                    break
            if reason is not None:
                live_ok.pop(nid, None)
                rejected.setdefault(nid, reason)

        # Defense-in-depth transitive downstream closure over all rejected roots.
        if rejected:
            prop = downstream_closures_within_branches(c_graph, set(rejected.keys()), routing)
            for nid in sorted(prop):
                if nid in live_ok:
                    live_ok.pop(nid, None)
                    rejected.setdefault(nid, "invalidated by rejected/cleaned upstream ancestor")

        plan["final_members"] = live_ok
        for nid in live_ok:
            if nid in backfilled_nodes:
                backing_pinned_nodes.add(nid)

    # Finalize candidate_def execution metadata deterministically.
    final_pinned_version_nodes = {
        nid: backfilled_nodes[nid] for nid in sorted(backing_pinned_nodes)
    }
    exec_meta = dict(candidate_def.execution or {})
    if final_pinned_version_nodes:
        exec_meta["pinned_upstream_identities"] = {
            "base_version_id": body.pin_source_version_id,
            "nodes": final_pinned_version_nodes,
        }
    else:
        exec_meta.pop("pinned_upstream_identities", None)
    exec_meta["version_reanchor"] = {
        "kind": REANCHOR_KIND,
        "target_graph_version_id": body.target_graph_version_id,
        "pin_source_version_id": body.pin_source_version_id,
    }
    candidate_def.execution = exec_meta

    new_version_id = await to_thread.run_sync(
        cases_mod.compute_case_version_id, workflow_id, candidate_def
    )

    # Prepare per-Case snapshot graphs and cryptographic case_inherited_nodes rows off-lock.
    case_write_bundle: list[dict[str, Any]] = []
    case_summaries: list[dict[str, Any]] = []

    for cid in sorted(case_plans.keys()):
        plan = case_plans[cid]
        final_members: dict[str, tuple[str, str, str, str, str]] = plan["final_members"]
        latest_parent = plan["latest_parent"]
        revision = plan["revision"]
        c_values = plan["values"]

        # Count nodes per source snapshot for explicit multi-source provenance.
        src_counts: dict[tuple[str, str], int] = {}
        for _, _, _, src_snap, src_ver in final_members.values():
            src_counts[(src_snap, src_ver)] = src_counts.get((src_snap, src_ver), 0) + 1
        source_snapshots_meta = [
            {"snapshot_id": ss, "version_id": sv, "node_count": cnt}
            for (ss, sv), cnt in sorted(src_counts.items())
        ]

        primary_parent_snap = (
            latest_parent.snapshot_id
            if latest_parent is not None
            else (source_snapshots_meta[0]["snapshot_id"] if source_snapshots_meta else None)
        )
        primary_parent_ver = (
            latest_parent.version_id
            if latest_parent is not None
            else (source_snapshots_meta[0]["version_id"] if source_snapshots_meta else None)
        )

        synced_graph = await to_thread.run_sync(
            lambda cv=c_values, lp=latest_parent, cur_cid=cid: _prepare_synced_case_graph(
                candidate_def,
                cv,
                resolved_catalog,
                triggering_case_id=cur_cid,
                version_id=new_version_id,
                parent_row=lp,
            )
        )
        scoped_graph = synced_graph.model_copy(deep=True)
        scoped_exec = dict(scoped_graph.execution or {})
        canvas_sync = dict(scoped_exec.get("canvas_sync") or {})
        canvas_sync.update(
            {
                "kind": REANCHOR_KIND,
                "version_id": new_version_id,
                "source_snapshot_id": primary_parent_snap,
                "source_version_id": primary_parent_ver,
                "source_snapshots": source_snapshots_meta,
                "reanchor_request_id": str(body.request_id),
            }
        )
        scoped_exec["canvas_sync"] = canvas_sync

        pinned_node_ids = set(final_pinned_version_nodes.keys())
        rec_shas = plan["rec_shas"]
        for snode in scoped_graph.nodes:
            if snode.kind != "algorithm" or snode.code_identity is None:
                continue
            if snode.id in final_members:
                exp_sha = (snode.code_identity or {}).get("sha256")
                if not exp_sha or rec_shas.get(final_members[snode.id][0]) != exp_sha:
                    snode.code_identity = None
            elif snode.id in pinned_node_ids:
                snode.code_identity = None

        scoped_pinned_nodes: dict[str, dict[str, Any]] = {}
        for nid, meta in final_pinned_version_nodes.items():
            if nid not in final_members:
                continue
            jid, orig_snap, orig_ver, src_snap, src_ver = final_members[nid]
            if rec_shas.get(jid) != meta["pinned_code_sha256"]:
                continue
            scoped_pinned_nodes[nid] = {
                **copy.deepcopy(meta),
                "live_code_sha256": None,
                "code_drifted": False,
                "live_code_status": "unverified",
                "source_job_id": jid,
                "source_snapshot_id": src_snap,
                "source_version_id": src_ver,
                "origin_snapshot_id": orig_snap,
                "origin_version_id": orig_ver,
            }
        if scoped_pinned_nodes:
            scoped_exec["pinned_upstream_identities"] = {
                "base_version_id": body.pin_source_version_id,
                "version_base_version_id": body.pin_source_version_id,
                "case_id": cid,
                "source_snapshot_id": primary_parent_snap,
                "nodes": scoped_pinned_nodes,
            }
        else:
            scoped_exec.pop("pinned_upstream_identities", None)
        scoped_graph.execution = scoped_exec
        tx_graph_json = await to_thread.run_sync(
            lambda g=scoped_graph: g.model_dump_json(exclude_none=True)
        )

        # Build per-row cryptographic manual-fork witnesses using each node's EXACT source & origin.
        inh_rows = []
        for nid, (jid, orig_snap, orig_ver, src_snap, src_ver) in sorted(final_members.items()):
            witness = manual_fork_witness(
                workflow_id=workflow_id,
                case_id=cid,
                version_id=new_version_id,
                source_version_id=src_ver,
                revision=revision,
                source_snapshot_id=src_snap,
                graph_node_id=nid,
                job_id=jid,
                origin_snapshot_id=orig_snap,
                origin_version_id=orig_ver,
            )
            inh_rows.append((nid, jid, src_snap, src_ver, orig_snap, orig_ver, witness))

        snapshot_id = str(uuid.uuid4())
        attempt_id = str(uuid.uuid4())
        case_write_bundle.append(
            {
                "case_id": cid,
                "case_name": plan["case_row"]["name"],
                "revision": revision,
                "values_json": json.dumps(c_values),
                "snapshot_id": snapshot_id,
                "attempt_id": attempt_id,
                "parent_snapshot_id": primary_parent_snap,
                "graph_json": tx_graph_json,
                "members": final_members,
                "inh_rows": inh_rows,
                "source_snapshots": source_snapshots_meta,
                "rejected_nodes": plan["rejected_nodes"],
            }
        )
        case_summaries.append(
            {
                "case_id": cid,
                "case_name": plan["case_row"]["name"],
                "revision": revision,
                "snapshot_id": None if body.dry_run else snapshot_id,
                "attempt_id": None if body.dry_run else attempt_id,
                "inherited_node_count": len(final_members),
                "pinned_node_count": len(scoped_pinned_nodes),
                "source_snapshots": source_snapshots_meta,
                "rejected_nodes": plan["rejected_nodes"],
            }
        )

    if body.dry_run:
        return {
            "dry_run": True,
            "workflow_id": workflow_id,
            "request_id": str(body.request_id),
            "new_version_id": new_version_id,
            "pinned_version_node_count": len(final_pinned_version_nodes),
            "unavailable_handle_count": len(unavailable_liveness_handles),
            "cases": case_summaries,
        }

    # Fail-closed before write commit: never silently commit a degraded/0-node version
    # when a producing node is offline/timed out or when any Case has rejected_nodes
    # (unless allow_partial_reanchor=True was explicitly supplied and no node was offline).
    if unavailable_liveness_handles:
        raise HTTPException(
            409,
            detail={
                "code": "reanchor_node_unavailable",
                "message": (
                    f"Cannot commit reanchor: {len(unavailable_liveness_handles)} handle(s) "
                    "could not be verified because the producing node was offline or timed out."
                ),
                "sample": unavailable_liveness_handles[:5],
            },
        )
    rejected_by_case = {
        c["case_id"]: c["rejected_nodes"] for c in case_summaries if c["rejected_nodes"]
    }
    if rejected_by_case and not body.allow_partial_reanchor:
        raise HTTPException(
            409,
            detail={
                "code": "reanchor_rejected_nodes",
                "message": (
                    f"Cannot commit reanchor: {len(rejected_by_case)} Case(s) have rejected nodes. "
                    "Inspect dry_run=true output or explicitly set allow_partial_reanchor=true."
                ),
                "rejected_by_case": rejected_by_case,
            },
        )

    # Phase 2: Atomic commit under fixed lock order (case_write_lock -> artifact_mutation -> db.write).
    def_json = await to_thread.run_sync(lambda: candidate_def.model_dump_json(exclude_none=True))
    cand_expected_final = expected_nodes_map(candidate_def)

    async def write(conn):
        cached = await _check_idempotency(conn, submission_key, fingerprint)
        if cached is not None:
            return cached, False

        # Re-verify CAS & zero concurrency inside the write barrier (eliminates TOCTOU).
        cur_draft_ts = await app.state.workflows._read_updated_ts(conn, workflow_id)
        if cur_draft_ts != body.expected_draft_updated_ts:
            raise HTTPException(409, "Workflow draft changed concurrently during reanchor")
        cur_head = await _latest_case_version_id(conn, workflow_id)
        if cur_head != body.expected_head_version_id:
            raise HTTPException(409, "Workflow head version changed concurrently during reanchor")
        if await _fetch(
            conn,
            "SELECT 1 FROM case_versions WHERE workflow_id=? AND version_id=?",
            (workflow_id, new_version_id),
        ):
            raise HTTPException(409, f"Target reanchor version_id {new_version_id} already exists")
        if await _fetch(
            conn,
            "SELECT 1 FROM case_attempts WHERE workflow_id=? "
            "AND state IN ('queued','running','recovering') LIMIT 1",
            (workflow_id,),
        ):
            raise HTTPException(409, "Active Case attempt started concurrently")
        if await _fetch(
            conn,
            "SELECT 1 FROM jobs WHERE workflow_id=? "
            "AND state IN ('pending','assigned','running','orphaned') LIMIT 1",
            (workflow_id,),
        ):
            raise HTTPException(409, "Live job started concurrently")

        fresh_cases = {
            row["case_id"]: row
            for row in await cases_mod.case_rows(conn, workflow_id, include_archived=True)
        }
        fresh_active = {cid for cid, r in fresh_cases.items() if r["archived_ts"] is None}
        if fresh_active != {item["case_id"] for item in case_write_bundle}:
            raise HTTPException(409, "Active Case set changed concurrently during reanchor")
        for item in case_write_bundle:
            if str(fresh_cases[item["case_id"]]["revision"]) != item["revision"]:
                raise HTTPException(409, f"Case {item['case_id']!r} revision changed concurrently")

        # Re-validate all referenced jobs & handles against active cleanup/migration claims.
        all_jids = sorted(
            {jid for item in case_write_bundle for jid, *_ in item["members"].values()}
        )
        if all_jids:
            await validate_job_references(conn, all_jids)
            ph = ",".join("?" for _ in all_jids)
            live_handles = await _fetch(
                conn,
                f"SELECT handle_id, deleted_ts FROM handles WHERE job_id IN ({ph}) "
                f"OR job_id IN (SELECT job_id FROM jobs WHERE parent_job_id IN ({ph}))",
                tuple(all_jids) + tuple(all_jids),
            )
            if any(del_ts is not None for _, del_ts in live_handles):
                raise HTTPException(409, "A referenced handle was deleted concurrently")
            if live_handles:
                await validate_input_references(conn, [h for h, _ in live_handles])

        # Ensure new_version_id timestamp is strictly newer than existing head.
        head_ts_rows = await _fetch(
            conn,
            "SELECT MAX(created_ts) FROM case_versions WHERE workflow_id=?",
            (workflow_id,),
        )
        prev_max_ts = float(head_ts_rows[0][0] or 0.0) if head_ts_rows else 0.0
        now = max(time.time(), prev_max_ts + 0.001)

        await conn.execute(
            "INSERT INTO case_versions (version_id, workflow_id, definition_json, created_ts) "
            "VALUES (?, ?, ?, ?)",
            (new_version_id, workflow_id, def_json, now),
        )

        for idx, item in enumerate(case_write_bundle):
            ts_i = now + idx * 1e-4
            sid = item["snapshot_id"]
            aid = item["attempt_id"]
            cid = item["case_id"]
            await conn.execute(
                "INSERT INTO snapshots (snapshot_id, workflow_id, graph_json, created_ts, "
                "parent_snapshot_id, case_id) VALUES (?, ?, ?, ?, ?, ?)",
                (sid, workflow_id, item["graph_json"], ts_i, item["parent_snapshot_id"], cid),
            )
            await conn.execute(
                "INSERT INTO case_attempts (attempt_id, workflow_id, case_id, version_id, "
                "batch_id, case_revision, values_json, snapshot_id, state, created_ts, mode, "
                "target_node_id, snapshot_published) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, 'sync', NULL, 1)",
                (
                    aid,
                    workflow_id,
                    cid,
                    new_version_id,
                    f"reanchor:{body.request_id}:{cid}",
                    item["revision"],
                    item["values_json"],
                    sid,
                    ts_i,
                ),
            )
            if item["members"]:
                await conn.executemany(
                    "INSERT INTO snapshot_jobs (snapshot_id, job_id, graph_node_id) VALUES (?, ?, ?)",
                    [(sid, jid, nid) for nid, (jid, *_) in item["members"].items()],
                )
                await conn.executemany(
                    "INSERT INTO case_inherited_nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [(sid, *row) for row in item["inh_rows"]],
                )

            # In-transaction self-verification: every inserted snapshot MUST pass
            # load_parent_members with zero rejections before SAVEPOINT commits.
            verified = await load_parent_members(
                conn,
                workflow_id=workflow_id,
                case_id=cid,
                version=new_version_id,
                parent=sid,
                parent_mode="sync",
                parent_target_node_id=None,
                parent_revisions={item["revision"]},
                expected_nodes=cand_expected_final,
            )
            bad_nodes = [
                nid
                for nid in item["members"]
                if not verified.get(nid, (None, None, None, False))[3]
            ]
            if bad_nodes:
                raise HTTPException(
                    500,
                    f"In-transaction lineage verification failed for Case {cid!r} nodes {bad_nodes[:5]}",
                )

        receipt = {
            "dry_run": False,
            "workflow_id": workflow_id,
            "request_id": str(body.request_id),
            "new_version_id": new_version_id,
            "created_ts": now,
            "pinned_version_node_count": len(final_pinned_version_nodes),
            "cases": case_summaries,
        }
        await conn.execute(
            "INSERT INTO execution_submissions (request_id, request_fingerprint, response_json, created_ts) "
            "VALUES (?, ?, ?, ?)",
            (submission_key, fingerprint, json.dumps(receipt), now),
        )
        return receipt, True

    async with app.state.workflows.case_write_lock, app.state.db.artifact_mutation():
        receipt, committed = await app.state.db.write(write)

    if committed:
        await to_thread.run_sync(cases_mod._cache_case_version, app, new_version_id, candidate_def)
        hub = getattr(app.state, "hub", None)
        if hub is not None and hasattr(hub, "case_snapshots"):
            for item in case_write_bundle:
                hub.case_snapshots[item["snapshot_id"]] = item["case_id"]
        log.info(
            "Committed atomic Case version reanchor",
            workflow_id=workflow_id,
            new_version_id=new_version_id,
            cases=len(case_write_bundle),
            request_id=str(body.request_id),
        )
    return receipt


async def rollback_reanchored_version(
    workflow_id: str,
    version_id: str,
    body: CaseVersionRollbackReanchorRequest,
    request: Request,
) -> dict[str, Any]:
    """Atomically roll back an UNUSED re-anchored version (0 physical artifacts deleted)."""
    require_operator(request)
    app = request.app
    from hololab.gateway import cases as cases_mod

    submission_key = f"rollback-reanchor:{workflow_id}:{version_id}:{body.request_id}"
    fp_payload = {"version_id": version_id, **body.model_dump(mode="json", exclude={"dry_run"})}
    fingerprint = _request_fingerprint("rollback-reanchor", workflow_id, fp_payload)

    if not body.dry_run:
        async with app.state.db.read() as conn:
            cached = await _check_idempotency(conn, submission_key, fingerprint)
            if cached is not None:
                return cached

    async def _survey_and_check(conn):
        head_vid = await _latest_case_version_id(conn, workflow_id)
        if head_vid != version_id:
            raise HTTPException(
                409, f"Version {version_id!r} is not the current head version ({head_vid!r})"
            )
        ver_rows = await _fetch(
            conn,
            "SELECT definition_json FROM case_versions WHERE workflow_id=? AND version_id=?",
            (workflow_id, version_id),
        )
        if not ver_rows:
            raise HTTPException(404, "Version not found")
        ver_graph = WorkflowGraph.model_validate_json(ver_rows[0][0])
        reanchor_meta = (ver_graph.execution or {}).get("version_reanchor")
        if not isinstance(reanchor_meta, dict) or reanchor_meta.get("kind") != REANCHOR_KIND:
            raise HTTPException(
                409, "Only versions created by operator_multi_source_reanchor can be rolled back"
            )
        if await _fetch(
            conn,
            "SELECT 1 FROM case_attempts WHERE workflow_id=? "
            "AND state IN ('queued','running','recovering') LIMIT 1",
            (workflow_id,),
        ):
            raise HTTPException(409, "Workflow has active Case attempts")
        if await _fetch(
            conn,
            "SELECT 1 FROM jobs WHERE workflow_id=? "
            "AND state IN ('pending','assigned','running','orphaned') LIMIT 1",
            (workflow_id,),
        ):
            raise HTTPException(409, "Workflow has live jobs")

        attempts = await _fetch(
            conn,
            "SELECT attempt_id, case_id, snapshot_id, mode, state FROM case_attempts "
            "WHERE workflow_id=? AND version_id=?",
            (workflow_id, version_id),
        )
        non_sync = [a for a in attempts if a[3] != "sync" or a[4] != "pending"]
        if non_sync:
            raise HTTPException(
                409,
                f"Cannot roll back version {version_id!r}: {len(non_sync)} non-sync/executed attempt(s) exist",
            )
        snap_ids = sorted({a[2] for a in attempts if a[2] is not None})
        if snap_ids:
            ph = ",".join("?" for _ in snap_ids)
            native_jobs = await _fetch(
                conn,
                f"SELECT job_id FROM jobs WHERE snapshot_id IN ({ph}) LIMIT 1",
                tuple(snap_ids),
            )
            if native_jobs:
                raise HTTPException(
                    409,
                    f"Cannot roll back version {version_id!r}: native job {native_jobs[0][0]} executed on it",
                )
        prev_rows = await _fetch(
            conn,
            "SELECT version_id FROM case_versions WHERE workflow_id=? AND version_id!=? "
            "ORDER BY created_ts DESC, version_id DESC LIMIT 1",
            (workflow_id, version_id),
        )
        restored_head = prev_rows[0][0] if prev_rows else None
        return snap_ids, len(attempts), restored_head

    # Pre-check outside write lock + ArtifactIndex exclusive check.
    async with app.state.db.read() as conn:
        snap_ids, attempt_count, restored_head = await _survey_and_check(conn)

    index = await ArtifactIndex.load(app.state.db)
    for sid in snap_ids:
        imp = await to_thread.run_sync(_build_impact, index, sid, workflow_id)
        if imp.exclusive_job_ids or imp.physical_artifacts or imp.blocked:
            raise HTTPException(
                409,
                f"Snapshot {sid!r} has exclusive jobs/artifacts or live jobs; refusing rollback",
            )

    if body.dry_run:
        return {
            "dry_run": True,
            "workflow_id": workflow_id,
            "rolled_back_version_id": version_id,
            "snapshots_to_remove": len(snap_ids),
            "attempts_to_remove": attempt_count,
            "physical_bytes_deleted": 0,
            "restored_head_version_id": restored_head,
        }

    async def write(conn):
        cached = await _check_idempotency(conn, submission_key, fingerprint)
        if cached is not None:
            return cached, [], False
        tx_snaps, tx_att_cnt, tx_restored = await _survey_and_check(conn)
        if tx_snaps:
            ph = ",".join("?" for _ in tx_snaps)
            # Ensure every job in tx_snaps is still referenced by another surviving snapshot.
            excl = await _fetch(
                conn,
                f"""
                SELECT sj.job_id FROM snapshot_jobs sj
                WHERE sj.snapshot_id IN ({ph})
                  AND NOT EXISTS (
                      SELECT 1 FROM snapshot_jobs sj2
                      JOIN snapshots s2 ON s2.snapshot_id = sj2.snapshot_id
                      WHERE sj2.job_id = sj.job_id AND sj2.snapshot_id NOT IN ({ph})
                  )
                LIMIT 1
                """,
                tuple(tx_snaps) + tuple(tx_snaps),
            )
            if excl:
                raise HTTPException(
                    409,
                    f"Job {excl[0][0]} became exclusive to {version_id!r}; refusing rollback",
                )
            # Ensure no other surviving snapshot references these snapshots in case_inherited_nodes.
            inh_refs = await _fetch(
                conn,
                f"""
                SELECT snapshot_id, graph_node_id FROM case_inherited_nodes
                WHERE (source_snapshot_id IN ({ph}) OR origin_snapshot_id IN ({ph}))
                  AND snapshot_id NOT IN ({ph})
                LIMIT 1
                """,
                tuple(tx_snaps) + tuple(tx_snaps) + tuple(tx_snaps),
            )
            if inh_refs:
                raise HTTPException(
                    409,
                    f"Surviving snapshot {inh_refs[0][0]} references {version_id!r} in "
                    "case_inherited_nodes; refusing rollback",
                )
            await conn.execute(
                f"UPDATE snapshots SET parent_snapshot_id=NULL WHERE parent_snapshot_id IN ({ph})",
                tuple(tx_snaps),
            )
            await conn.execute(
                f"DELETE FROM snapshots WHERE snapshot_id IN ({ph})",
                tuple(tx_snaps),
            )
        await conn.execute(
            "DELETE FROM case_attempts WHERE workflow_id=? AND version_id=?",
            (workflow_id, version_id),
        )
        await conn.execute(
            "DELETE FROM case_versions WHERE workflow_id=? AND version_id=?",
            (workflow_id, version_id),
        )
        receipt = {
            "dry_run": False,
            "workflow_id": workflow_id,
            "rolled_back_version_id": version_id,
            "snapshots_removed": len(tx_snaps),
            "attempts_removed": tx_att_cnt,
            "physical_bytes_deleted": 0,
            "restored_head_version_id": tx_restored,
        }
        await conn.execute(
            "INSERT INTO execution_submissions (request_id, request_fingerprint, response_json, created_ts) "
            "VALUES (?, ?, ?, ?)",
            (submission_key, fingerprint, json.dumps(receipt), time.time()),
        )
        return receipt, tx_snaps, True

    async with app.state.workflows.case_write_lock, app.state.db.artifact_mutation():
        receipt, removed_snaps, committed = await app.state.db.write(write)

    if committed:
        cases_mod._version_cache(app).pop(version_id, None)
        hub = getattr(app.state, "hub", None)
        if hub is not None and hasattr(hub, "case_snapshots"):
            for sid in removed_snaps:
                hub.case_snapshots.pop(sid, None)
        log.info(
            "Rolled back unused reanchored Case version",
            workflow_id=workflow_id,
            rolled_back_version_id=version_id,
            restored_head_version_id=receipt["restored_head_version_id"],
        )
    return receipt
