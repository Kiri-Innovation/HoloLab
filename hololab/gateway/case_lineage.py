"""Strict provenance verification for Case-inherited jobs.

When an older superseded snapshot is deleted via ``DELETE /api/snapshots/{id}``,
``snapshot_delete`` preserves any job family (single job or fan-out parent plus
shards) still referenced by a surviving snapshot, while the foreign key on
``case_attempts.snapshot_id`` sets the deleted snapshot's attempt pointer to
``NULL``.

Surviving snapshots still carry cryptographic inheritance proofs in
``case_inherited_nodes`` (and, for incremental whole-graph reuse, full witnesses
in ``case_job_witnesses``). This module validates those proofs strictly so valid
same-Case inherited members remain usable after origin deletion without ever
relaxing cross-Case, cross-workflow, cross-version, cross-revision, or forged
identity boundaries.
"""

from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import dataclass

from hololab.gateway.preparation import digest
from hololab.package_identity import package_key


@dataclass(frozen=True)
class OriginAttempt:
    workflow_id: str
    case_id: str
    version_id: str
    case_revision: str
    lineage_revision: str | None = None


@dataclass(frozen=True)
class InheritanceProof:
    source_snapshot_id: str
    source_version_id: str
    origin_snapshot_id: str
    origin_version_id: str
    witness_sha256: str


@dataclass(frozen=True)
class ExpectedNodeIdentity:
    algorithm_name: str
    algorithm_version: str
    code_sha256: str | None = None


def parse_code_identity_sha256(record_json: str | None) -> str | None:
    if not record_json:
        return None
    try:
        record = json.loads(record_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    sha = record.get("sha256")
    return sha if isinstance(sha, str) and sha else None


def parse_job_witness(witness_json: str | None, job_id: str) -> tuple[dict, str] | None:
    if not witness_json:
        return None
    try:
        witness = json.loads(witness_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(witness, dict):
        return None
    outputs = witness.get("outputs")
    if not isinstance(outputs, dict) or not outputs:
        return None
    for entry in outputs.values():
        if not isinstance(entry, (list, tuple)) or len(entry) < 2 or entry[1] != job_id:
            return None
    try:
        sha = digest(witness)
    except (TypeError, ValueError):
        return None
    return witness, sha


def verify_inherited_proof(
    *,
    workflow_id: str,
    case_id: str,
    parent_snapshot_id: str,
    parent_version_id: str,
    parent_revisions: Collection[str],
    parent_mode: str | None,
    parent_target_node_id: str | None,
    graph_node_id: str,
    job_id: str,
    job_snapshot_id: str,
    proof: InheritanceProof | None,
    origin_version_valid: bool,
    source_version_valid: bool,
    job_witness_json: str | None,
    origin_deleted: bool,
) -> bool:
    if proof is None:
        return False
    if (
        not proof.source_snapshot_id
        or not proof.source_version_id
        or not proof.origin_snapshot_id
        or not proof.origin_version_id
        or not proof.witness_sha256
    ):
        return False
    if proof.origin_snapshot_id != job_snapshot_id:
        return False
    if proof.source_snapshot_id == parent_snapshot_id:
        return False
    if not origin_version_valid or not source_version_valid:
        return False

    revisions = {rev for rev in parent_revisions if isinstance(rev, str) and rev != ""}

    # Pathway 1: manual single-node inheritance or shared-canvas sync run.
    if parent_target_node_id is not None or parent_mode == "sync":
        expected_manual_fork = {
            digest(
                [
                    "manual-fork",
                    workflow_id,
                    case_id,
                    parent_version_id,
                    proof.source_version_id,
                    rev,
                    proof.source_snapshot_id,
                    graph_node_id,
                    job_id,
                    proof.origin_snapshot_id,
                    proof.origin_version_id,
                ]
            )
            for rev in revisions
        }
        if proof.witness_sha256 in expected_manual_fork:
            return True
        if parent_target_node_id is None or proof.source_version_id != parent_version_id:
            return False
        expected_manual = {
            digest(
                [
                    "manual",
                    workflow_id,
                    case_id,
                    parent_version_id,
                    rev,
                    proof.source_snapshot_id,
                    graph_node_id,
                    job_id,
                    proof.origin_snapshot_id,
                ]
            )
            for rev in revisions
        }
        if proof.witness_sha256 not in expected_manual:
            return False
        # Legacy same-version manual proofs cannot silently claim a different
        # origin version without a job witness after origin deletion.
        return not (
            origin_deleted
            and proof.origin_version_id != parent_version_id
            and parse_job_witness(job_witness_json, job_id) is None
        )

    # Pathway 2: whole-graph incremental reuse written by case_reuse.
    if parent_mode == "incremental":
        parsed = parse_job_witness(job_witness_json, job_id)
        if parsed is None:
            return False
        return proof.witness_sha256 == parsed[1]

    # Whole-graph full runs never inherit nodes.
    return False


def resolve_member_origin_version(
    *,
    workflow_id: str,
    case_id: str,
    parent_snapshot_id: str,
    parent_version_id: str,
    parent_revisions: Collection[str],
    parent_mode: str | None,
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
    expected_node: ExpectedNodeIdentity | None = None,
    require_same_version_or_proof: bool = True,
) -> str | None:
    """Return the verified ``origin_version_id`` for a member job, or ``None``."""
    if (
        job_workflow_id != workflow_id
        or job_graph_node_id != graph_node_id
        or job_state != "done"
        or job_reused_from_job_id is not None
        or not job_snapshot_id
        or has_deleted_handle
        or has_non_done_shard
    ):
        return None

    revisions = {rev for rev in parent_revisions if isinstance(rev, str) and rev != ""}

    # Branch 1: origin snapshot still exists as a Case attempt.
    if origin is not None:
        if origin.workflow_id != workflow_id or origin.case_id != case_id:
            return None
        if proof is not None and (
            proof.origin_snapshot_id != job_snapshot_id
            or proof.origin_version_id != origin.version_id
            or not verify_inherited_proof(
                workflow_id=workflow_id,
                case_id=case_id,
                parent_snapshot_id=parent_snapshot_id,
                parent_version_id=parent_version_id,
                parent_revisions=revisions,
                parent_mode=parent_mode,
                parent_target_node_id=parent_target_node_id,
                graph_node_id=graph_node_id,
                job_id=job_id,
                job_snapshot_id=job_snapshot_id,
                proof=proof,
                origin_version_valid=proof_origin_version_valid,
                source_version_valid=proof_source_version_valid,
                job_witness_json=job_witness_json,
                origin_deleted=False,
            )
        ):
            return None
        if require_same_version_or_proof:
            origin_revs = {
                rev
                for rev in (origin.case_revision, origin.lineage_revision)
                if isinstance(rev, str) and rev != ""
            }
            same_version_and_revision = origin.version_id == parent_version_id and bool(
                origin_revs & revisions
            )
            if not same_version_and_revision and proof is None:
                return None
        return origin.version_id

    # Branch 2: origin attempt missing. Only accept if the origin snapshot was
    # genuinely deleted (not a surviving legacy/unscoped or foreign snapshot)
    # and the surviving parent holds a cryptographically verified proof.
    if origin_snapshot_exists or job_snapshot_id == parent_snapshot_id:
        return None
    if proof is None:
        return None
    if not verify_inherited_proof(
        workflow_id=workflow_id,
        case_id=case_id,
        parent_snapshot_id=parent_snapshot_id,
        parent_version_id=parent_version_id,
        parent_revisions=revisions,
        parent_mode=parent_mode,
        parent_target_node_id=parent_target_node_id,
        graph_node_id=graph_node_id,
        job_id=job_id,
        job_snapshot_id=job_snapshot_id,
        proof=proof,
        origin_version_valid=proof_origin_version_valid,
        source_version_valid=proof_source_version_valid,
        job_witness_json=job_witness_json,
        origin_deleted=True,
    ):
        return None

    # Extra defense-in-depth when verifying a deleted origin on manual /
    # cross-version fork / synced runs: confirm the job's algorithm and
    # recorded code identity match the current version's node definition.
    if expected_node is not None and (
        proof.origin_version_id == parent_version_id
        or parent_target_node_id is not None
        or parent_mode == "sync"
    ):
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

    return proof.origin_version_id
