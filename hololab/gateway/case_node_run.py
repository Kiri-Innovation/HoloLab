"""Single-node Case runs over exact, immutable Case/version membership."""

import copy
import json
import time

from anyio import to_thread
from fastapi import HTTPException

from hololab.constants import is_conditional, is_constant, is_portal, is_portal_out
from hololab.gateway.artifact_lifecycle import validate_input_references
from hololab.gateway.case_fork_sync import (
    _parse_values_json,
    build_case_inheritance_rows,
    compute_retained_members,
    find_latest_case_parent,
    has_case_attempt_revisions_view,
    sync_sibling_cases_to_version,
)
from hololab.gateway.case_lineage import (
    ExpectedNodeIdentity,
    InheritanceProof,
    OriginAttempt,
    parse_code_identity_sha256,
    resolve_member_origin_version,
    verify_inherited_proof,
)
from hololab.gateway.case_reuse import CaseReuse
from hololab.gateway.cases import fetch
from hololab.gateway.conditional import resolve_effective_source, resolve_graph_routing
from hololab.gateway.execution import run_snapshot
from hololab.gateway.parameter_comparison import strict_value_equal
from hololab.gateway.preparation import (
    digest,
    merge_continuation,
    prepare_execution,
    resolve_verified_historical_pack_handle,
    validate_prepared_graph,
)
from hololab.gateway.run_timing import publish_job_link, take_case_timing
from hololab.logging import get_logger
from hololab.package_identity import package_key

_MAX_LEGACY_MANUAL_CHAIN_HOPS = 32


async def _verify_downgraded_manual_chain(
    conn,
    *,
    workflow_id: str,
    case_id: str,
    parent_snapshot_id: str,
    parent_version_id: str,
    parent_revisions: set[str],
    parent_target_node_id: str | None,
    graph_node_id: str,
    job_id: str,
    job_workflow_id: str | None,
    job_graph_node_id: str | None,
    job_snapshot_id: str | None,
    job_state: str | None,
    job_reused_from_job_id: str | None,
    job_algorithm_name: str | None,
    job_algorithm_version: str | None,
    has_deleted_handle: bool,
    has_non_done_shard: bool,
    origin: OriginAttempt | None,
    origin_snapshot_exists: bool,
    proof: InheritanceProof | None,
    proof_origin_version_valid: bool,
    proof_source_version_valid: bool,
    job_witness_json: str | None,
    job_code_identity_json: str | None,
    expected_node: ExpectedNodeIdentity | None,
) -> str | None:
    """Strictly verify a pre-hotfix legacy ``manual`` hop chain back to a strong proof anchor.

    Recovers snapshots written before ``build_case_inheritance_rows`` preserved
    ``manual-fork`` proofs across same-version hops (where ``origin_version_id !=
    parent_version_id`` and the origin snapshot was subsequently deleted).
    Every hop is cryptographically verified, scoped to the exact same workflow
    and Case, checked for membership in ``snapshot_jobs``, guarded against
    cycles and hop-depth exhaustion, and anchored at an intact ``manual-fork``
    (or witnessed ``incremental``) proof before matching ``expected_node``.
    """
    if (
        job_workflow_id != workflow_id
        or job_graph_node_id != graph_node_id
        or job_state != "done"
        or job_reused_from_job_id is not None
        or not job_snapshot_id
        or has_deleted_handle
        or has_non_done_shard
        or origin is not None
        or origin_snapshot_exists
        or job_snapshot_id == parent_snapshot_id
        or proof is None
        or parent_target_node_id is None
        or not proof_origin_version_valid
        or not proof_source_version_valid
        or proof.origin_snapshot_id != job_snapshot_id
        or proof.origin_version_id == parent_version_id
        or proof.source_version_id != parent_version_id
    ):
        return None

    use_view = await has_case_attempt_revisions_view(conn)
    attempt_table = "case_attempt_revisions" if use_view else "case_attempts"
    rev_select = (
        "a.case_revision, a.lineage_revision" if use_view else "a.case_revision, a.case_revision"
    )
    origin_version = proof.origin_version_id
    visited: set[str] = {parent_snapshot_id}

    cur_snapshot_id = parent_snapshot_id
    cur_version_id = parent_version_id
    cur_revisions = {r for r in parent_revisions if isinstance(r, str) and r != ""}
    cur_target = parent_target_node_id
    cur_proof = proof
    anchored = False

    for _ in range(_MAX_LEGACY_MANUAL_CHAIN_HOPS):
        if (
            cur_target is None
            or not cur_revisions
            or cur_proof.source_version_id != cur_version_id
            or cur_proof.origin_snapshot_id != job_snapshot_id
            or cur_proof.origin_version_id != origin_version
            or not cur_proof.source_snapshot_id
            or cur_proof.source_snapshot_id == cur_snapshot_id
        ):
            return None
        expected_manual = {
            digest(
                [
                    "manual",
                    workflow_id,
                    case_id,
                    cur_version_id,
                    rev,
                    cur_proof.source_snapshot_id,
                    graph_node_id,
                    job_id,
                    job_snapshot_id,
                ]
            )
            for rev in cur_revisions
        }
        if cur_proof.witness_sha256 not in expected_manual:
            return None

        next_snapshot_id = cur_proof.source_snapshot_id
        if next_snapshot_id in visited:
            return None
        visited.add(next_snapshot_id)

        rows = await fetch(
            conn,
            f"""
            SELECT a.version_id, {rev_select}, a.mode, a.target_node_id,
                   p.source_snapshot_id, p.source_version_id,
                   p.origin_snapshot_id, p.origin_version_id, p.witness_sha256,
                   EXISTS (SELECT 1 FROM case_versions cv
                           WHERE cv.version_id=p.origin_version_id AND cv.workflow_id=?),
                   EXISTS (SELECT 1 FROM case_versions cv
                           WHERE cv.version_id=p.source_version_id AND cv.workflow_id=?)
            FROM snapshots s
            JOIN {attempt_table} a
              ON a.snapshot_id=s.snapshot_id AND a.workflow_id=s.workflow_id AND a.case_id=s.case_id
            JOIN snapshot_jobs sj
              ON sj.snapshot_id=s.snapshot_id AND sj.graph_node_id=? AND sj.job_id=?
            JOIN case_inherited_nodes p
              ON p.snapshot_id=s.snapshot_id AND p.graph_node_id=sj.graph_node_id AND p.job_id=sj.job_id
            WHERE s.snapshot_id=? AND s.workflow_id=? AND s.case_id=?
              AND (a.target_node_id IS NULL OR a.snapshot_published=1)
            ORDER BY a.created_ts DESC, a.attempt_id DESC
            LIMIT 1
            """,
            (
                workflow_id,
                workflow_id,
                graph_node_id,
                job_id,
                next_snapshot_id,
                workflow_id,
                case_id,
            ),
        )
        if not rows:
            return None
        (
            next_version_id,
            next_case_rev,
            next_lineage_rev,
            next_mode,
            next_target,
            next_src_snap,
            next_src_ver,
            next_orig_snap,
            next_orig_ver,
            next_witness_sha,
            next_orig_ver_valid,
            next_src_ver_valid,
        ) = rows[0]
        if (
            next_version_id != cur_proof.source_version_id
            or next_orig_snap != job_snapshot_id
            or next_orig_ver != origin_version
            or not next_orig_ver_valid
            or not next_src_ver_valid
        ):
            return None

        next_revs = {r for r in (next_case_rev, next_lineage_rev) if isinstance(r, str) and r != ""}
        next_proof = InheritanceProof(
            source_snapshot_id=next_src_snap,
            source_version_id=next_src_ver,
            origin_snapshot_id=next_orig_snap,
            origin_version_id=next_orig_ver,
            witness_sha256=next_witness_sha,
        )
        if verify_inherited_proof(
            workflow_id=workflow_id,
            case_id=case_id,
            parent_snapshot_id=next_snapshot_id,
            parent_version_id=next_version_id,
            parent_revisions=next_revs,
            parent_mode=next_mode,
            parent_target_node_id=next_target,
            graph_node_id=graph_node_id,
            job_id=job_id,
            job_snapshot_id=job_snapshot_id,
            proof=next_proof,
            origin_version_valid=bool(next_orig_ver_valid),
            source_version_valid=bool(next_src_ver_valid),
            job_witness_json=job_witness_json,
            origin_deleted=True,
        ):
            anchored = True
            break

        cur_snapshot_id = next_snapshot_id
        cur_version_id = next_version_id
        cur_revisions = next_revs
        cur_target = next_target
        cur_proof = next_proof

    if not anchored:
        return None

    if expected_node is not None:
        if not job_algorithm_name or not job_algorithm_version:
            return None
        if package_key(job_algorithm_name, job_algorithm_version) != package_key(
            expected_node.algorithm_name, expected_node.algorithm_version
        ):
            return None
        if expected_node.code_sha256:
            recorded_sha = parse_code_identity_sha256(job_code_identity_json)
            if recorded_sha != expected_node.code_sha256:
                return None

    return origin_version


async def load_parent_members(
    conn,
    *,
    workflow_id: str,
    case_id: str,
    version: str,
    parent: str | None,
    parent_mode: str | None,
    parent_target_node_id: str | None,
    parent_revisions: set[str],
    expected_nodes: dict[str, ExpectedNodeIdentity],
):
    if not parent:
        return {}
    rows = await fetch(
        conn,
        """
        SELECT sj.graph_node_id, j.job_id, j.workflow_id, j.graph_node_id, j.snapshot_id,
               j.state, j.reused_from_job_id, j.algorithm_name, j.algorithm_version,
               origin.workflow_id, origin.case_id, origin.version_id,
               origin.case_revision, origin.lineage_revision,
               EXISTS (SELECT 1 FROM snapshots os WHERE os.snapshot_id=j.snapshot_id),
               proof.source_snapshot_id, proof.source_version_id,
               proof.origin_snapshot_id, proof.origin_version_id, proof.witness_sha256,
               EXISTS (SELECT 1 FROM case_versions cv
                       WHERE cv.version_id=proof.origin_version_id AND cv.workflow_id=?),
               EXISTS (SELECT 1 FROM case_versions cv
                       WHERE cv.version_id=proof.source_version_id AND cv.workflow_id=?),
               witness.witness_json,
               jci.record_json,
               EXISTS (SELECT 1 FROM handles h
                       WHERE (h.job_id=j.job_id
                              OR h.job_id IN (SELECT child.job_id FROM jobs child
                                              WHERE child.parent_job_id=j.job_id))
                         AND h.deleted_ts IS NOT NULL),
               EXISTS (SELECT 1 FROM jobs child
                       WHERE child.parent_job_id=j.job_id AND child.state!='done')
        FROM snapshot_jobs sj JOIN jobs j USING (job_id)
        LEFT JOIN case_attempt_revisions origin ON origin.attempt_id = (
            SELECT oa.attempt_id FROM case_attempts oa
            WHERE oa.snapshot_id = j.snapshot_id
            ORDER BY oa.created_ts DESC, oa.rowid DESC
            LIMIT 1
        )
        LEFT JOIN case_inherited_nodes proof
          ON proof.snapshot_id=sj.snapshot_id AND proof.graph_node_id=sj.graph_node_id
          AND proof.job_id=sj.job_id
        LEFT JOIN case_job_witnesses witness ON witness.job_id=j.job_id
        LEFT JOIN job_code_identities jci ON jci.job_id=j.job_id
        WHERE sj.snapshot_id=? AND j.parent_job_id IS NULL
        ORDER BY j.created_ts,j.job_id
        """,
        (workflow_id, workflow_id, parent),
    )
    latest = {}
    for row in rows:
        (
            gnode,
            job_id,
            job_workflow_id,
            job_graph_node_id,
            job_snapshot_id,
            job_state,
            job_reused_from_job_id,
            job_algorithm_name,
            job_algorithm_version,
            origin_workflow_id,
            origin_case_id,
            origin_version_id,
            origin_case_revision,
            origin_lineage_revision,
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
        origin = (
            OriginAttempt(
                workflow_id=origin_workflow_id,
                case_id=origin_case_id,
                version_id=origin_version_id,
                case_revision=origin_case_revision,
                lineage_revision=origin_lineage_revision,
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
        resolved_version = resolve_member_origin_version(
            workflow_id=workflow_id,
            case_id=case_id,
            parent_snapshot_id=parent,
            parent_version_id=version,
            parent_revisions=parent_revisions,
            parent_mode=parent_mode,
            parent_target_node_id=parent_target_node_id,
            graph_node_id=gnode,
            job_id=job_id,
            job_workflow_id=job_workflow_id,
            job_graph_node_id=job_graph_node_id,
            job_snapshot_id=job_snapshot_id,
            job_state=job_state,
            job_reused_from_job_id=job_reused_from_job_id,
            job_algorithm_name=job_algorithm_name,
            job_algorithm_version=job_algorithm_version,
            has_deleted_handle=bool(has_deleted_handle),
            has_non_done_shard=bool(has_non_done_shard),
            origin=origin,
            origin_snapshot_exists=bool(origin_snapshot_exists),
            proof=proof,
            proof_origin_version_valid=bool(proof_origin_version_valid),
            proof_source_version_valid=bool(proof_source_version_valid),
            job_witness_json=job_witness_json,
            job_code_identity_json=job_code_identity_json,
            expected_node=expected_nodes.get(gnode),
            require_same_version_or_proof=True,
        )
        if resolved_version is None:
            resolved_version = await _verify_downgraded_manual_chain(
                conn,
                workflow_id=workflow_id,
                case_id=case_id,
                parent_snapshot_id=parent,
                parent_version_id=version,
                parent_revisions=parent_revisions,
                parent_target_node_id=parent_target_node_id,
                graph_node_id=gnode,
                job_id=job_id,
                job_workflow_id=job_workflow_id,
                job_graph_node_id=job_graph_node_id,
                job_snapshot_id=job_snapshot_id,
                job_state=job_state,
                job_reused_from_job_id=job_reused_from_job_id,
                job_algorithm_name=job_algorithm_name,
                job_algorithm_version=job_algorithm_version,
                has_deleted_handle=bool(has_deleted_handle),
                has_non_done_shard=bool(has_non_done_shard),
                origin=origin,
                origin_snapshot_exists=bool(origin_snapshot_exists),
                proof=proof,
                proof_origin_version_valid=bool(proof_origin_version_valid),
                proof_source_version_valid=bool(proof_source_version_valid),
                job_witness_json=job_witness_json,
                job_code_identity_json=job_code_identity_json,
                expected_node=expected_nodes.get(gnode),
            )
        latest[gnode] = (job_id, job_snapshot_id, resolved_version, resolved_version is not None)
    return latest


async def run_case_node(
    app,
    workflow_id,
    attempt_id,
    case_id,
    definition,
    values,
    target,
    published,
    *,
    preloaded_catalog=None,
    preverified_code_identities=None,
):
    started = time.monotonic()
    timing = take_case_timing(app, attempt_id)
    graph = definition.model_copy()
    graph.variable_values = values
    from hololab.gateway.conditional import (
        is_unselected_if_input_edge,
        resolve_target_routing,
    )

    target_node = next((n for n in graph.nodes if n.id == target), None)
    if target_node is not None and is_conditional(target_node):
        raise ValueError("IF 节点在调度前自动选路，无需单独运行")  # noqa: RUF001
    if target_node is not None and is_portal(target_node):
        raise ValueError("传送门节点仅负责透传连线，无需单独运行")  # noqa: RUF001
    prepare_kwargs = {}
    if preloaded_catalog is not None:
        prepare_kwargs["preloaded_catalog"] = preloaded_catalog
    if preverified_code_identities is not None:
        prepare_kwargs["preverified_code_identities"] = preverified_code_identities
    prepared = await prepare_execution(
        app,
        graph,
        required={target},
        timing_id=timing[0] if timing else None,
        **prepare_kwargs,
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
    routing = resolve_graph_routing(prepared, use_frozen=True)
    target_routing = (
        resolve_target_routing(prepared, target, base_routing=routing, variable_values=values)
        if target in routing.inactive_nodes
        else routing
    )
    if routing.decisions:
        from hololab.gateway.if_selection_cache import upsert_routing_if_selections

        async def _cache_if(conn):
            await upsert_routing_if_selections(
                conn, workflow_id, case_id, prepared, routing, variable_values=values
            )

        await app.state.db.write(_cache_if)
    # Keep global structural checks, the target's input/type checks, and any
    # IF nodes directly feeding the target (including when the target sits in an
    # unselected outer branch). Other tasks' device availability and unconnected
    # inputs must not block this job.
    from hololab.gateway.portals import portal_source_id

    incoming = [edge for edge in prepared.edges if edge.target == target]
    relevant_nodes = {target}
    relevant_edges = {edge.id for edge in incoming}
    routing_stack = [
        edge.source
        for edge in incoming
        if edge.source in nodes
        and (is_conditional(nodes[edge.source]) or is_portal(nodes[edge.source]))
    ]
    while routing_stack:
        rid = routing_stack.pop()
        if rid in relevant_nodes:
            continue
        relevant_nodes.add(rid)
        rnode = nodes.get(rid)
        if rnode is not None and is_portal_out(rnode):
            src_pid = portal_source_id(rnode)
            if src_pid and src_pid in nodes and src_pid not in relevant_nodes:
                routing_stack.append(src_pid)
        for edge in prepared.edges:
            if edge.target == rid and not is_unselected_if_input_edge(
                prepared, target_routing, edge, node_by_id=nodes
            ):
                relevant_edges.add(edge.id)
                if edge.source in nodes and (
                    is_conditional(nodes[edge.source]) or is_portal(nodes[edge.source])
                ):
                    routing_stack.append(edge.source)
    relevant = {
        "graph",
        *(f"node:{nid}" for nid in relevant_nodes),
        *(f"edge:{eid}" for eid in relevant_edges),
    }

    async with app.state.db.read() as conn:
        (current,) = await fetch(
            conn,
            "SELECT version_id,case_revision,batch_id FROM case_attempts WHERE attempt_id=?",
            (attempt_id,),
        )
        version, revision, attempt_batch_id = current
        expected_parent_version_id: str | None = None
        expected_parent_snapshot_id: str | None = None
        pinned_live_observations: dict[str, dict] = {}
        if attempt_batch_id:
            batch_rows = await fetch(
                conn,
                "SELECT attempts_json FROM case_batches WHERE workflow_id=? AND batch_id=?",
                (workflow_id, attempt_batch_id),
            )
            if batch_rows and batch_rows[0][0]:
                try:
                    batch_entries = json.loads(batch_rows[0][0])
                except (TypeError, ValueError):
                    batch_entries = []
                for entry in batch_entries if isinstance(batch_entries, list) else ():
                    if isinstance(entry, dict) and entry.get("attempt_id") == attempt_id:
                        expected_parent_version_id = entry.get("pinned_base_version_id")
                        expected_parent_snapshot_id = entry.get("pinned_source_snapshot_id")
                        obs = entry.get("pinned_live_observations")
                        if isinstance(obs, dict):
                            pinned_live_observations = obs
                        break
        parent_row = await find_latest_case_parent(
            conn,
            workflow_id=workflow_id,
            case_id=case_id,
            version_id=version,
            revision=revision,
            before_attempt_id=attempt_id,
        )
        if expected_parent_snapshot_id is not None and (
            parent_row is None
            or parent_row.snapshot_id != expected_parent_snapshot_id
            or (
                expected_parent_version_id is not None
                and parent_row.version_id != expected_parent_version_id
            )
        ):
            raise ValueError(
                f"期望的历史源快照 {expected_parent_snapshot_id} (版本 {expected_parent_version_id}) "
                "在执行前已变化或不再为当前 Case 最新父快照，已中止执行。"  # noqa: RUF001
            )
        parent = parent_row.snapshot_id if parent_row is not None else None
        parent_version = parent_row.version_id if parent_row is not None else version
        retained = await compute_retained_members(
            conn,
            app,
            workflow_id=workflow_id,
            case_id=case_id,
            current_version_id=version,
            current_graph=definition,
            prepared_graph=prepared,
            revision=revision,
            parent_row=parent_row,
            target=target,
        )
        recorded_retained_records: dict[str, str | None] = {}
        recorded_retained_shas: dict[str, str | None] = {}
        if retained:
            ret_job_ids = [job_id for job_id, _, _ in retained.values()]
            placeholders = ",".join("?" for _ in ret_job_ids)
            for jid, rec_json in await fetch(
                conn,
                f"SELECT job_id, record_json FROM job_code_identities WHERE job_id IN ({placeholders})",
                tuple(ret_job_ids),
            ):
                recorded_retained_records[jid] = rec_json
                recorded_retained_shas[jid] = parse_code_identity_sha256(rec_json)

    # Recover read-only historical port declarations ONLY for completed,
    # same-Case lineage-and-identity-verified upstream nodes (both retired
    # legacy versions AND online same-name/same-version packs that may have
    # drifted in place). Verified historical declarations take priority over
    # live catalog entries for retained upstream nodes; invalid/tampered
    # historical evidence or known live drift without verified history blocks
    # fallback to the live pack (fail-closed). Never borrows from another Case,
    # never mutates execution.packs or code_identity, and never guesses from a
    # newer Pack version.
    def_by_id = {n.id: n for n in definition.nodes}
    prepared_pack_keys: set[tuple[str, str]] = set()
    live_pack_shas_by_key: dict[tuple[str, str], set[str]] = {}
    for p in (prepared.execution or {}).get("packs", []):
        if isinstance(p, dict) and p.get("name") and p.get("version"):
            pk_key = package_key(p["name"], p["version"])
            prepared_pack_keys.add(pk_key)
            sha = p.get("code_sha256") or (p.get("publication") or {}).get("code_sha256")
            if isinstance(sha, str) and sha:
                live_pack_shas_by_key.setdefault(pk_key, set()).add(sha)
    registry = getattr(app.state, "registry", None)
    if registry is not None and hasattr(registry, "all_sessions"):
        for session in registry.all_sessions():
            for pk in getattr(session, "packs", ()):
                sha = getattr(pk, "code_sha256", None)
                if isinstance(sha, str) and sha:
                    live_pack_shas_by_key.setdefault(package_key(pk.name, pk.version), set()).add(
                        sha
                    )

    historical_node_packs = {}
    blocked_live_nodes: set[str] = set()
    for nid, (job_id, _, _) in retained.items():
        if nid == target:
            continue
        pnode = nodes.get(nid)
        if pnode is None or pnode.kind != "algorithm":
            continue
        status, handle = resolve_verified_historical_pack_handle(
            pnode,
            definition_node=def_by_id.get(nid),
            job_code_identity_json=recorded_retained_records.get(job_id),
        )
        if status == "ok" and handle is not None:
            historical_node_packs[nid] = handle
            continue
        if status == "invalid":
            blocked_live_nodes.add(nid)
            continue
        pkg_key = package_key(pnode.algorithm_name, pnode.algorithm_version)
        if pkg_key in prepared_pack_keys:
            job_sha = recorded_retained_shas.get(job_id)
            live_obs = pinned_live_observations.get(nid) or {}
            live_shas = live_pack_shas_by_key.get(pkg_key, set())
            obs_live_sha = live_obs.get("live_code_sha256")
            if (
                bool(live_obs.get("code_drifted"))
                or (
                    isinstance(obs_live_sha, str)
                    and obs_live_sha
                    and job_sha
                    and obs_live_sha != job_sha
                )
                or (live_shas and job_sha and any(s != job_sha for s in live_shas))
            ):
                blocked_live_nodes.add(nid)

    def _validate():
        if historical_node_packs or blocked_live_nodes:
            try:
                validate_prepared_graph(
                    app.state.registry,
                    prepared,
                    target_node_id=target,
                    historical_node_packs=historical_node_packs or None,
                    blocked_live_nodes=blocked_live_nodes or None,
                )
                return
            except TypeError:
                pass
        try:
            validate_prepared_graph(app.state.registry, prepared, target_node_id=target)
        except TypeError:
            validate_prepared_graph(app.state.registry, prepared)

    try:
        await to_thread.run_sync(_validate)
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
        outputs = {}
        for edge in incoming:
            resolved = resolve_effective_source(
                prepared, target_routing, edge.source, edge.sourceHandle
            )
            if resolved is None:
                decision = target_routing.decisions.get(edge.source)
                if decision and decision.error:
                    raise ValueError(
                        f"IF 节点 {edge.source} 条件错误：{decision.error}"  # noqa: RUF001
                    )
                raise ValueError(
                    f"IF 节点 {edge.source} 未能解析有效上游输入，请检查条件及选中分支连线。"  # noqa: RUF001
                )
            real_src, real_port = resolved
            if is_constant(nodes[real_src]):
                continue
            producer = retained.get(real_src)
            rows = (
                await fetch(
                    conn,
                    """
                SELECT handle_id FROM handles
                WHERE job_id=? AND output_port_name=? AND deleted_ts IS NULL
                """,
                    (producer[0], real_port),
                )
                if producer
                else []
            )
            if len(rows) != 1:
                via_note = (
                    f"（经 IF 节点 {edge.source} 选中分支 {target_routing.decisions[edge.source].selected_port}）"  # noqa: RUF001
                    if is_conditional(nodes[edge.source])
                    and edge.source in target_routing.decisions
                    else ""
                )
                raise ValueError(
                    f"上游节点 {real_src} 的 {real_port} 没有可用结果{via_note}。"
                    "请先在当前 Case 下按当前配置运行该上游节点后重试。"
                )
            outputs.setdefault(real_src, {})[real_port] = rows[0][0]

        # Determine whether this unchanged single-node run can Continue (append
        # in place) onto the Case's current head Run, matching pre-Cases
        # Continue semantics. Any graph/version/variable/code change, rerun of
        # an already-run node, non-head historical Run, incremental Run, or
        # failed/active Run cleanly Forks a new snapshot instead.
        can_continue = False
        continue_protected: set[str] = set()
        if (
            parent_row is not None
            and parent is not None
            and parent_row.version_id == version
            and parent_row.mode != "incremental"
            and revision in {parent_row.case_revision, parent_row.lineage_revision}
        ):
            parent_values = _parse_values_json(parent_row.values_json)
            if parent_values is not None and strict_value_equal(values, parent_values):
                head_rows = await fetch(
                    conn,
                    "SELECT snapshot_id FROM snapshots WHERE workflow_id=? AND case_id=? "
                    "ORDER BY created_ts DESC, rowid DESC LIMIT 1",
                    (workflow_id, case_id),
                )
                prep_err_rows = await fetch(
                    conn,
                    "SELECT 1 FROM snapshot_preparation_errors WHERE snapshot_id=? LIMIT 1",
                    (parent,),
                )
                prior_attempt_rows = await fetch(
                    conn,
                    "SELECT state, mode, version_id FROM case_attempts "
                    "WHERE snapshot_id=? AND attempt_id!=?",
                    (parent, attempt_id),
                )
                parent_job_rows = await fetch(
                    conn,
                    """
                    SELECT sj.graph_node_id, j.state, j.parent_job_id
                    FROM snapshot_jobs sj JOIN jobs j ON j.job_id = sj.job_id
                    WHERE sj.snapshot_id = ?
                    UNION ALL
                    SELECT j.graph_node_id, j.state, j.parent_job_id
                    FROM jobs j
                    WHERE j.snapshot_id = ?
                      AND NOT EXISTS (
                          SELECT 1 FROM snapshot_jobs sj2
                          WHERE sj2.snapshot_id = j.snapshot_id AND sj2.job_id = j.job_id
                      )
                    """,
                    (parent, parent),
                )
                prior_attempts_clean = bool(prior_attempt_rows) and all(
                    p_ver == version
                    and p_mode != "incremental"
                    and (p_state == "done" or (p_state == "pending" and p_mode == "sync"))
                    for p_state, p_mode, p_ver in prior_attempt_rows
                )
                all_jobs_done = all(j_state == "done" for _, j_state, _ in parent_job_rows)
                target_unrun = all(gnode != target for gnode, _, _ in parent_job_rows)
                existing_root_nodes = {
                    gnode
                    for gnode, _, parent_job_id in parent_job_rows
                    if gnode and parent_job_id is None
                }
                if (
                    head_rows
                    and head_rows[0][0] == parent
                    and not prep_err_rows
                    and prior_attempts_clean
                    and all_jobs_done
                    and target_unrun
                    and existing_root_nodes <= retained.keys()
                ):
                    can_continue = True
                    continue_protected = set(existing_root_nodes)

    async def validate_inputs(conn):
        await validate_input_references(
            conn, [handle for ports in outputs.values() for handle in ports.values()]
        )

    async def record_lineage(conn):
        if expected_parent_snapshot_id is not None:
            snap_check = await fetch(
                conn,
                "SELECT 1 FROM snapshots WHERE snapshot_id=? AND workflow_id=? AND case_id=?",
                (expected_parent_snapshot_id, workflow_id, case_id),
            )
            if not snap_check:
                raise HTTPException(
                    409,
                    f"Source snapshot {expected_parent_snapshot_id} no longer exists for Case {case_id!r}",
                )
            tx_parent = await find_latest_case_parent(
                conn,
                workflow_id=workflow_id,
                case_id=case_id,
                version_id=version,
                revision=revision,
                before_attempt_id=attempt_id,
            )
            if (
                tx_parent is None
                or tx_parent.snapshot_id != expected_parent_snapshot_id
                or (
                    expected_parent_version_id is not None
                    and tx_parent.version_id != expected_parent_version_id
                )
            ):
                raise HTTPException(
                    409,
                    f"Case {case_id!r} parent snapshot changed concurrently during execution; "
                    f"expected {expected_parent_snapshot_id}",
                )
        await validate_inputs(conn)
        await conn.execute(
            "UPDATE case_attempts SET snapshot_published=1 WHERE attempt_id=?", (attempt_id,)
        )

    snapshot = None
    created_new_snapshot = True
    if can_continue and parent is not None:
        baseline = await app.state.workflows.get_snapshot(parent)
        if (
            baseline is not None
            and baseline.workflow_id == workflow_id
            and baseline.case_id == case_id
        ):
            # Protect ONLY already-executed task nodes plus non-task (constant /
            # IF / portal) ancestors along active edges — never protect unrun
            # task nodes (such as target or an unselected IF branch), which have
            # no frozen execution evidence in baseline and must use `prepared`.
            baseline_nodes = {n.id: n for n in baseline.graph.nodes}
            baseline_routing = resolve_graph_routing(baseline.graph, use_frozen=True)
            protected = set(continue_protected)
            frontier = set(protected)
            while frontier:
                ancestors = {
                    e.source
                    for e in baseline.graph.edges
                    if e.target in frontier
                    and not is_unselected_if_input_edge(
                        baseline.graph, baseline_routing, e, node_by_id=baseline_nodes
                    )
                    and e.source in baseline_nodes
                    and baseline_nodes[e.source].kind != "algorithm"
                }
                for fid in frontier:
                    fnode = baseline_nodes.get(fid)
                    if fnode is not None and is_portal_out(fnode):
                        src_pid = portal_source_id(fnode)
                        if (
                            src_pid
                            and src_pid in baseline_nodes
                            and baseline_nodes[src_pid].kind != "algorithm"
                        ):
                            ancestors.add(src_pid)
                new_ancestors = ancestors - protected
                if not new_ancestors:
                    break
                protected |= new_ancestors
                frontier = new_ancestors
            protected.discard(target)
            continued_graph = await to_thread.run_sync(
                lambda: merge_continuation(baseline.graph, prepared, protected)
            )
            base_pinned = (baseline.graph.execution or {}).get("pinned_upstream_identities")
            if isinstance(base_pinned, dict) and isinstance(base_pinned.get("nodes"), dict):
                kept_pinned = {
                    nid: copy.deepcopy(meta)
                    for nid, meta in base_pinned["nodes"].items()
                    if nid in protected
                }
                if kept_pinned:
                    continued_graph.execution = {
                        **(continued_graph.execution or {}),
                        "pinned_upstream_identities": {
                            **{k: v for k, v in base_pinned.items() if k != "nodes"},
                            "nodes": kept_pinned,
                        },
                    }
            snapshot = await app.state.workflows.extend_case_snapshot(
                baseline,
                continued_graph,
                protected=protected,
                workflow_id=workflow_id,
                case_id=case_id,
                attempt_id=attempt_id,
                version_id=version,
                target_node_id=target,
                check_inputs=validate_inputs,
            )
            if snapshot is not None:
                created_new_snapshot = False

    if snapshot is None:
        # Preserve frozen historical code identities on retained inherited nodes
        # ONLY when the underlying job actually recorded a matching code identity
        # in job_code_identities (never fabricate status="recorded" for unrecorded
        # legacy jobs), and record Case-scoped pinned upstream provenance.
        def_by_id = {n.id: n for n in definition.nodes}
        for pnode in prepared.nodes:
            if pnode.id in retained and pnode.kind == "algorithm" and pnode.code_identity is None:
                dnode = def_by_id.get(pnode.id)
                expected_sha = (
                    (dnode.code_identity or {}).get("sha256") if dnode is not None else None
                )
                if (
                    dnode is not None
                    and dnode.code_identity
                    and expected_sha
                    and recorded_retained_shas.get(retained[pnode.id][0]) == expected_sha
                ):
                    pnode.code_identity = copy.deepcopy(dnode.code_identity)
        version_pinned = (definition.execution or {}).get("pinned_upstream_identities")
        if isinstance(version_pinned, dict) and isinstance(version_pinned.get("nodes"), dict):
            scoped_nodes = {}
            for nid, meta in version_pinned["nodes"].items():
                if nid not in retained:
                    continue
                job_id, origin_snap, origin_ver = retained[nid]
                expected_pinned_sha = meta.get("pinned_code_sha256")
                if (
                    not expected_pinned_sha
                    or recorded_retained_shas.get(job_id) != expected_pinned_sha
                ):
                    continue
                live_obs = pinned_live_observations.get(nid)
                if isinstance(live_obs, dict):
                    obs_fields = {
                        "live_code_sha256": live_obs.get("live_code_sha256"),
                        "code_drifted": bool(live_obs.get("code_drifted")),
                        "live_code_status": live_obs.get("live_code_status", "unverified"),
                    }
                else:
                    obs_fields = {
                        "live_code_sha256": None,
                        "code_drifted": False,
                        "live_code_status": "unverified",
                    }
                scoped_nodes[nid] = {
                    **copy.deepcopy(meta),
                    **obs_fields,
                    "source_job_id": job_id,
                    "source_snapshot_id": parent,
                    "source_version_id": parent_version,
                    "origin_snapshot_id": origin_snap,
                    "origin_version_id": origin_ver,
                }
            if scoped_nodes:
                prepared.execution = {
                    **(prepared.execution or {}),
                    "pinned_upstream_identities": {
                        "base_version_id": version_pinned.get("base_version_id"),
                        "case_id": case_id,
                        "source_snapshot_id": parent,
                        "nodes": scoped_nodes,
                    },
                }
        snapshot = await app.state.workflows.create_snapshot(
            workflow_id=workflow_id,
            graph=prepared,
            owns_prepared_graph=True,
            case_attempt=(attempt_id, case_id),
            parent_snapshot_id=parent,
            check_fork_parent=record_lineage,
            inherited_members=[(job, node) for node, (job, _, _) in retained.items()],
            case_inheritance=build_case_inheritance_rows(
                workflow_id=workflow_id,
                case_id=case_id,
                version_id=version,
                parent_snapshot_id=parent,
                parent_version_id=parent_version,
                revision=revision,
                retained=retained,
                is_sync=False,
            ),
        )
    snapshot_at = time.monotonic()
    try:
        await published(snapshot.snapshot_id, created_new=created_new_snapshot)
    except TypeError:
        await published(snapshot.snapshot_id)
    if created_new_snapshot:
        await sync_sibling_cases_to_version(
            app,
            workflow_id=workflow_id,
            version_id=version,
            definition=definition,
            triggering_case_id=case_id,
            catalog=preloaded_catalog,
        )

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
        explicit_target_node_id=target,
    )
