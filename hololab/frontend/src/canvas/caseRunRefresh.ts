import type { JobUpdatePayload, SnapshotDetail, SnapshotJob } from "../wire";

export type CaseCanvasJob = SnapshotJob & {
  snapshot_id: string;
  historical_only?: boolean;
};

export type CaseDisplayAttemptRef = {
  attempt_id: string;
  case_id: string;
  version_id: string;
  case_revision: string;
  snapshot_id: string | null;
  state: string;
  target_node_id?: string | null;
  snapshot_published?: boolean;
};

const MAX_RECENT_SNAPSHOTS = 64;

type CaseJobUpdate = Pick<
  JobUpdatePayload,
  "workflow_id" | "case_id" | "state" | "parent_job_id" | "snapshot_id" | "graph_node_id" | "job_id"
>;

const STATE_RANK: Record<string, number> = {
  pending: 1,
  queued: 1,
  assigned: 2,
  running: 3,
  done: 4,
  failed: 4,
  cancelled: 4,
  interrupted: 4,
};

function stateRank(state: string): number {
  return STATE_RANK[state] ?? 0;
}

function pickProgress(
  existing: SnapshotJob["progress"],
  incoming: SnapshotJob["progress"],
): SnapshotJob["progress"] {
  if (!incoming) return existing ?? null;
  if (!existing) return incoming;
  if (existing.total === incoming.total && existing.current > incoming.current) {
    return existing;
  }
  return incoming;
}

export function shouldRefreshCase(
  recent: Set<string>,
  workflowId: string | null,
  caseId: string,
  job: CaseJobUpdate,
): boolean {
  if (
    !workflowId ||
    !caseId ||
    job.workflow_id !== workflowId ||
    job.case_id !== caseId ||
    job.state !== "running" ||
    job.parent_job_id ||
    !job.snapshot_id ||
    !job.graph_node_id ||
    !job.job_id
  ) {
    return false;
  }
  const key = JSON.stringify([workflowId, caseId, job.snapshot_id]);
  if (recent.has(key)) return false;
  if (recent.size >= MAX_RECENT_SNAPSHOTS) recent.delete(recent.values().next().value!);
  recent.add(key);
  return true;
}

export function isScopedCaseJobUpdate(
  workflowId: string | null,
  caseId: string,
  job: CaseJobUpdate,
): job is CaseJobUpdate & { snapshot_id: string; graph_node_id: string; job_id: string } {
  return Boolean(
    workflowId &&
      caseId &&
      job.workflow_id === workflowId &&
      job.case_id === caseId &&
      job.snapshot_id &&
      job.graph_node_id &&
      job.job_id,
  );
}

export function mergeCaseSnapshotJobUpdate(
  prev: readonly SnapshotJob[],
  p: JobUpdatePayload,
): SnapshotJob[] {
  const idx = prev.findIndex((j) => j.job_id === p.job_id);
  const now = Date.now() / 1000;
  if (idx >= 0) {
    const existing = prev[idx];
    const existingRank = stateRank(existing.state);
    const incomingRank = stateRank(p.state);
    // Never regress a monotonic HTTP/WS state (running or terminal) back to an
    // earlier non-terminal frame, while still allowing orphaned transitions.
    if (incomingRank > 0 && existingRank > incomingRank) {
      return prev as SnapshotJob[];
    }
    const next = prev.slice();
    next[idx] = {
      ...existing,
      state: p.state,
      progress: p.progress ?? existing.progress ?? null,
      fail_reason: p.fail?.reason ?? existing.fail_reason ?? null,
      fail_exit_code: p.fail?.exit_code ?? existing.fail_exit_code ?? null,
      fail_message: p.fail?.message ?? existing.fail_message ?? null,
      output_handles: p.output_handles ?? existing.output_handles ?? null,
      expected_shards: existing.expected_shards ?? p.expected_shards ?? null,
      started_ts: existing.started_ts ?? p.started_ts ?? null,
      updated_ts: now,
    };
    return next;
  }
  return prev.concat({
    job_id: p.job_id,
    workflow_id: p.workflow_id,
    node_id: null,
    graph_node_id: p.graph_node_id,
    algorithm_name: p.algorithm_name,
    algorithm_version: p.algorithm_version,
    state: p.state,
    progress: p.progress ?? null,
    fail_reason: p.fail?.reason ?? null,
    fail_exit_code: p.fail?.exit_code ?? null,
    fail_message: p.fail?.message ?? null,
    params: {},
    analysis_params_pending: true,
    input_handles: {},
    output_handles: p.output_handles ?? null,
    parent_job_id: p.parent_job_id ?? null,
    shard_element_id: p.shard_element_id ?? null,
    expected_shards: p.expected_shards ?? null,
    shard_element_ids: p.shard_element_ids ?? null,
    started_ts: p.started_ts ?? null,
    created_ts: now,
    updated_ts: now,
  });
}

export function reconcileSnapshotJobsWithLive(
  fetched: readonly SnapshotJob[],
  live: readonly SnapshotJob[],
): SnapshotJob[] {
  if (!live.length) return fetched as SnapshotJob[];
  const byId = new Map<string, SnapshotJob>();
  for (const job of fetched) byId.set(job.job_id, job);
  for (const wsJob of live) {
    const existing = byId.get(wsJob.job_id);
    if (!existing) {
      byId.set(wsJob.job_id, wsJob);
      continue;
    }
    const existingRank = stateRank(existing.state);
    const wsRank = stateRank(wsJob.state);
    if (existingRank > 0 && wsRank > existingRank) {
      byId.set(wsJob.job_id, {
        ...existing,
        state: wsJob.state,
        progress: pickProgress(existing.progress, wsJob.progress),
        fail_reason: wsJob.fail_reason ?? existing.fail_reason ?? null,
        fail_exit_code: wsJob.fail_exit_code ?? existing.fail_exit_code ?? null,
        fail_message: wsJob.fail_message ?? existing.fail_message ?? null,
        output_handles: wsJob.output_handles ?? existing.output_handles ?? null,
        expected_shards: existing.expected_shards ?? wsJob.expected_shards ?? null,
        started_ts: existing.started_ts ?? wsJob.started_ts ?? null,
        updated_ts: Math.max(existing.updated_ts, wsJob.updated_ts),
      });
    } else if (wsRank === existingRank && wsJob.state === "running") {
      byId.set(wsJob.job_id, {
        ...existing,
        progress: pickProgress(existing.progress, wsJob.progress),
        expected_shards: existing.expected_shards ?? wsJob.expected_shards ?? null,
        started_ts: existing.started_ts ?? wsJob.started_ts ?? null,
      });
    }
  }
  return Array.from(byId.values());
}

export function overlayCaseCanvasJobs(
  baseJobs: readonly CaseCanvasJob[],
  liveSnapshotId: string | undefined,
  liveJobs: readonly SnapshotJob[] | undefined,
  effectiveSnapshotId: string | null | undefined,
  hasAuthoritativeLiveSnapshot: boolean,
): CaseCanvasJob[] {
  if (!liveSnapshotId || !liveJobs?.length) {
    return baseJobs as CaseCanvasJob[];
  }
  // Once GET /cases points to liveSnapshotId AND GET /snapshots/{liveSnapshotId}
  // has loaded (already reconciled with live WS frames), baseJobs is authoritative.
  if (effectiveSnapshotId === liveSnapshotId && hasAuthoritativeLiveSnapshot) {
    return baseJobs as CaseCanvasJob[];
  }
  const liveNodes = new Set(
    liveJobs.map((j) => j.graph_node_id).filter((id): id is string => Boolean(id)),
  );
  const kept = baseJobs.filter((j) => !j.graph_node_id || !liveNodes.has(j.graph_node_id));
  const overlaid: CaseCanvasJob[] = liveJobs.map((job) => ({
    ...job,
    snapshot_id: liveSnapshotId,
  }));
  return kept.concat(overlaid);
}

/** Pick the authoritative Case attempt whose snapshot drives the canvas.
 *
 *  While a freshly admitted attempt has not published a snapshot yet (including
 *  cross-version / cross-revision Forks), keep displaying the same Case's most
 *  recent published snapshot so unaffected upstream nodes and previews do not
 *  flash empty. Never crosses Case boundaries. */
export function resolveCaseDisplayAttempt<T extends CaseDisplayAttemptRef>(
  attempts: readonly T[],
  caseId: string,
): T | undefined {
  const latest = attempts.find((a) => a.case_id === caseId);
  if (!latest) return undefined;
  if (latest.snapshot_id) return latest;
  if (!latest.snapshot_published) {
    return attempts.find((a) => a.case_id === caseId && Boolean(a.snapshot_id));
  }
  return undefined;
}

/** Resolve the SnapshotDetail to project onto the canvas for ``caseId``.
 *
 *  On a legitimate Fork (`S1 -> S2`), ``effectiveAttempt.snapshot_id`` moves to
 *  ``S2`` as soon as ``GET /cases`` lands, while ``GET /snapshots/S2`` may still
 *  be in flight. Retaining the same Case's newest already-cached snapshot as a
 *  transitional base until ``S2`` arrives prevents unchanged upstream nodes from
 *  flashing empty and unmounting their previews. Never crosses Case boundaries
 *  and never resurrects a deleted snapshot (`snapshot_id === null`). */
export function resolveCaseDisplayedSnapshot<T extends CaseDisplayAttemptRef>(
  attempts: readonly T[],
  caseId: string,
  effectiveAttempt: T | undefined,
  snapshotsById: Readonly<Record<string, SnapshotDetail>>,
): { snapshot: SnapshotDetail | undefined; authoritative: boolean } {
  const sid = effectiveAttempt?.snapshot_id;
  if (!sid) return { snapshot: undefined, authoritative: false };
  const exact = snapshotsById[sid];
  if (exact) return { snapshot: exact, authoritative: true };
  const fallback = attempts.find(
    (a) => a.case_id === caseId && Boolean(a.snapshot_id && snapshotsById[a.snapshot_id]),
  );
  if (fallback?.snapshot_id) {
    return { snapshot: snapshotsById[fallback.snapshot_id], authoritative: false };
  }
  return { snapshot: undefined, authoritative: false };
}

/** Reject delayed out-of-order WS updates from a superseded Run of the same Case. */
export function shouldIgnoreLiveCaseSnapshot<T extends CaseDisplayAttemptRef>(
  attempts: readonly T[],
  caseId: string,
  incomingSnapshotId: string,
  effectiveSnapshotId: string | null | undefined,
  currentLiveSnapshotId: string | null | undefined,
): boolean {
  const caseAttempts = attempts.filter((a) => a.case_id === caseId && Boolean(a.snapshot_id));
  const incomingIdx = caseAttempts.findIndex((a) => a.snapshot_id === incomingSnapshotId);
  if (incomingIdx >= 0 && effectiveSnapshotId && incomingSnapshotId !== effectiveSnapshotId) {
    return true;
  }
  if (currentLiveSnapshotId && currentLiveSnapshotId !== incomingSnapshotId) {
    const currentIdx = caseAttempts.findIndex((a) => a.snapshot_id === currentLiveSnapshotId);
    // Current live overlay is a freshly-dispatched snapshot not yet in GET /cases,
    // while the incoming frame belongs to an older already-known Run.
    if (currentIdx === -1 && incomingIdx >= 0) {
      return true;
    }
    // Both snapshots are known in GET /cases (newest-first): never regress to an older Run.
    if (currentIdx >= 0 && incomingIdx > currentIdx) {
      return true;
    }
  }
  return false;
}
