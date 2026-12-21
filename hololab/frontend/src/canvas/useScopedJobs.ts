import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { listJobs } from "../api";
import type { JobSummary, JobUpdatePayload } from "../wire";
import type { RecentJobRow } from "./RecentJobsPanel";
import type { PanelScope } from "./ScopeFilter";

export interface ScopedJobsContext {
  workflowId: string | null;
  scope: PanelScope;
  selectedCaseId: string;
}

export function jobSummaryToScopedRow(j: JobSummary): RecentJobRow {
  const row: RecentJobRow = {
    job_id: j.job_id,
    snapshot_id: j.snapshot_id ?? null,
    case_id: j.case_id ?? null,
    algorithm_name: j.algorithm_name,
    algorithm_version: j.algorithm_version,
    state: j.state,
    graph_node_id: j.graph_node_id,
    progress: j.progress,
    created_ts: j.created_ts,
    updated_ts: j.updated_ts,
    started_ts: j.started_ts ?? null,
    parent_job_id: j.parent_job_id ?? null,
    shard_element_id: j.shard_element_id ?? null,
    expected_shards: j.expected_shards ?? null,
    shard_element_ids: j.shard_element_ids ?? null,
    fail_reason: j.fail_reason,
  };
  (row as unknown as { workflow_id?: string }).workflow_id = j.workflow_id;
  return row;
}

const SCOPED_STATE_RANK: Record<string, number> = {
  pending: 1,
  queued: 1,
  assigned: 2,
  running: 3,
  done: 4,
  failed: 4,
  cancelled: 4,
  interrupted: 4,
};

function scopedStateRank(state: string): number {
  return SCOPED_STATE_RANK[state] ?? 0;
}

function pickScopedProgress(
  existing: RecentJobRow["progress"],
  incoming: RecentJobRow["progress"],
): RecentJobRow["progress"] {
  if (!incoming) return existing ?? null;
  if (!existing) return incoming;
  if (existing.total === incoming.total && existing.current > incoming.current) {
    return existing;
  }
  return incoming;
}

export function reconcileScopedRowsWithLive(
  fetched: Record<string, RecentJobRow>,
  live: Record<string, RecentJobRow>,
): Record<string, RecentJobRow> {
  let changed = false;
  const out: Record<string, RecentJobRow> = { ...fetched };
  for (const [id, row] of Object.entries(fetched)) {
    const prior = live[id];
    if (!prior) continue;
    const fetchedRank = scopedStateRank(row.state);
    const liveRank = scopedStateRank(prior.state);
    if (fetchedRank > 0 && liveRank > fetchedRank) {
      out[id] = {
        ...row,
        state: prior.state,
        progress: pickScopedProgress(row.progress, prior.progress),
        fail_reason: prior.fail_reason ?? row.fail_reason ?? null,
        started_ts: row.started_ts ?? prior.started_ts ?? null,
        expected_shards: row.expected_shards ?? prior.expected_shards ?? null,
        updated_ts: Math.max(row.updated_ts, prior.updated_ts),
      };
      changed = true;
    } else if (fetchedRank > 0 && liveRank === fetchedRank && prior.state === "running") {
      const mergedProgress = pickScopedProgress(row.progress, prior.progress);
      if (mergedProgress !== row.progress || (row.started_ts == null && prior.started_ts != null)) {
        out[id] = {
          ...row,
          progress: mergedProgress,
          started_ts: row.started_ts ?? prior.started_ts ?? null,
          expected_shards: row.expected_shards ?? prior.expected_shards ?? null,
        };
        changed = true;
      }
    }
  }
  return changed ? out : fetched;
}

/** Merge a live WS ``job_update`` frame into the currently-scoped Jobs panel map
 *  without ever leaking another workflow's, another Case's, or an unscoped
 *  legacy job into a Case-filtered view. */
export function mergeScopedJobUpdate(
  rowsById: Record<string, RecentJobRow>,
  payload: JobUpdatePayload,
  ctx: ScopedJobsContext,
  now = Date.now() / 1000,
): Record<string, RecentJobRow> {
  if (!ctx.workflowId || payload.workflow_id !== ctx.workflowId) {
    return rowsById;
  }
  const existing = rowsById[payload.job_id];
  if (ctx.scope === "case") {
    if (!ctx.selectedCaseId) return rowsById;
    const matchesDirectCase = payload.case_id === ctx.selectedCaseId;
    const matchesKnownLineage =
      payload.case_id == null &&
      (Boolean(existing) ||
        (payload.parent_job_id != null && Boolean(rowsById[payload.parent_job_id])));
    if (!matchesDirectCase && !matchesKnownLineage) {
      return rowsById;
    }
  }

  if (existing) {
    const existingRank = scopedStateRank(existing.state);
    const incomingRank = scopedStateRank(payload.state);
    if (incomingRank > 0 && existingRank > incomingRank) {
      return rowsById;
    }
  }

  const nextRow: RecentJobRow = {
    ...(existing ?? {
      job_id: payload.job_id,
      algorithm_name: payload.algorithm_name,
      algorithm_version: payload.algorithm_version,
      graph_node_id: payload.graph_node_id,
      created_ts: now,
      progress: null,
      updated_ts: now,
      fail_reason: null,
    }),
    snapshot_id: payload.snapshot_id ?? existing?.snapshot_id ?? null,
    case_id: payload.case_id !== undefined ? payload.case_id : (existing?.case_id ?? null),
    state: payload.state,
    graph_node_id: payload.graph_node_id ?? existing?.graph_node_id ?? null,
    progress: payload.progress ?? existing?.progress ?? null,
    fail_reason: payload.fail?.reason ?? existing?.fail_reason ?? null,
    updated_ts: now,
    started_ts: payload.started_ts ?? existing?.started_ts ?? null,
    parent_job_id: payload.parent_job_id ?? existing?.parent_job_id ?? null,
    shard_element_id: payload.shard_element_id ?? existing?.shard_element_id ?? null,
    expected_shards: payload.expected_shards ?? existing?.expected_shards ?? null,
    shard_element_ids: payload.shard_element_ids ?? existing?.shard_element_ids ?? null,
  };
  (nextRow as unknown as { workflow_id?: string }).workflow_id = payload.workflow_id;
  return { ...rowsById, [payload.job_id]: nextRow };
}

export function useScopedJobs(
  workflowId: string | null,
  scope: PanelScope,
  selectedCaseId: string,
  refreshKey: string,
) {
  const scopeKey = workflowId
    ? `${workflowId}:${scope}:${scope === "case" ? selectedCaseId : "*"}`
    : "";
  const [state, setState] = useState<{
    key: string;
    rowsById: Record<string, RecentJobRow>;
    loading: boolean;
  }>({ key: scopeKey, rowsById: {}, loading: Boolean(workflowId) });

  const ctxRef = useRef<ScopedJobsContext>({ workflowId, scope, selectedCaseId });
  ctxRef.current = { workflowId, scope, selectedCaseId };
  const scopeKeyRef = useRef(scopeKey);
  scopeKeyRef.current = scopeKey;
  const fetchGenRef = useRef(0);

  useEffect(() => {
    const gen = ++fetchGenRef.current;
    if (!workflowId) {
      setState({ key: "", rowsById: {}, loading: false });
      return;
    }
    if (scope === "case" && !selectedCaseId) {
      setState({ key: scopeKey, rowsById: {}, loading: true });
      return;
    }
    let cancelled = false;
    setState((prev) =>
      prev.key === scopeKey
        ? prev
        : { key: scopeKey, rowsById: {}, loading: true },
    );
    const req =
      scope === "case"
        ? listJobs({ workflowId, caseId: selectedCaseId, limit: 200 })
        : listJobs({ workflowId, includeCases: true, limit: 200 });
    void req
      .then((rows) => {
        if (cancelled || fetchGenRef.current !== gen) return;
        const next: Record<string, RecentJobRow> = {};
        for (const row of rows) {
          next[row.job_id] = jobSummaryToScopedRow(row);
        }
        setState((prev) => ({
          key: scopeKey,
          rowsById: prev.key === scopeKey ? reconcileScopedRowsWithLive(next, prev.rowsById) : next,
          loading: false,
        }));
      })
      .catch(() => {
        if (cancelled || fetchGenRef.current !== gen) return;
        setState((prev) =>
          prev.key === scopeKey
            ? { ...prev, loading: false }
            : { key: scopeKey, rowsById: {}, loading: false },
        );
      });
    return () => {
      cancelled = true;
    };
  }, [workflowId, scope, selectedCaseId, scopeKey, refreshKey]);

  const onJobUpdate = useCallback((payload: JobUpdatePayload) => {
    const ctx = ctxRef.current;
    const expectedKey = scopeKeyRef.current;
    setState((prev) => {
      if (prev.key !== expectedKey) return prev;
      const merged = mergeScopedJobUpdate(prev.rowsById, payload, ctx);
      return merged === prev.rowsById ? prev : { ...prev, rowsById: merged };
    });
  }, []);

  const jobs = useMemo(() => {
    if (state.key !== scopeKey) return [];
    return Object.values(state.rowsById).sort((a, b) => b.created_ts - a.created_ts);
  }, [state.key, state.rowsById, scopeKey]);

  const loading = state.key !== scopeKey ? Boolean(workflowId) : state.loading;

  return { jobs, loading, onJobUpdate };
}
