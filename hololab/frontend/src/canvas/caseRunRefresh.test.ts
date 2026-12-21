import { expect, test } from "vitest";
import {
  isScopedCaseJobUpdate,
  mergeCaseSnapshotJobUpdate,
  overlayCaseCanvasJobs,
  reconcileSnapshotJobsWithLive,
  resolveCaseDisplayAttempt,
  resolveCaseDisplayedSnapshot,
  shouldIgnoreLiveCaseSnapshot,
  shouldRefreshCase,
  type CaseCanvasJob,
  type CaseDisplayAttemptRef,
} from "./caseRunRefresh";
import type { JobUpdatePayload, SnapshotDetail, SnapshotJob } from "../wire";

const running: JobUpdatePayload = {
  workflow_id: "work",
  case_id: "case",
  snapshot_id: "snapshot",
  graph_node_id: "node",
  job_id: "job",
  algorithm_name: "test/pack",
  algorithm_version: "1.0.0",
  state: "running",
};

test("only a scoped root job with a complete identity wakes the current Case", () => {
  const recent = new Set<string>();
  for (const change of [
    { workflow_id: "other" },
    { case_id: "other" },
    { parent_job_id: "parent" },
    { snapshot_id: undefined },
    { graph_node_id: null },
    { job_id: "" },
    { state: "queued" },
  ]) {
    expect(shouldRefreshCase(recent, "work", "case", { ...running, ...change })).toBe(false);
  }
  expect(shouldRefreshCase(recent, "work", "case", running)).toBe(true);
});

test("interleaved jobs do not refetch a previously refreshed snapshot", () => {
  const recent = new Set<string>();
  const next = { ...running, snapshot_id: "next", job_id: "next-job" };
  expect(shouldRefreshCase(recent, "work", "case", running)).toBe(true);
  expect(shouldRefreshCase(recent, "work", "case", next)).toBe(true);
  expect(shouldRefreshCase(recent, "work", "case", { ...running, job_id: "same-snapshot" })).toBe(
    false,
  );
  expect(shouldRefreshCase(recent, "work", "case", { ...running, state: "done" })).toBe(false);
  expect(shouldRefreshCase(recent, "work", "case", running)).toBe(false);
  expect(shouldRefreshCase(recent, "work", "case", next)).toBe(false);
});

test("live WS merge supports root jobs, fan-out shards, and monotonic state updates", () => {
  expect(isScopedCaseJobUpdate("work", "case", running)).toBe(true);
  expect(isScopedCaseJobUpdate("work", "other", running)).toBe(false);

  const afterParent = mergeCaseSnapshotJobUpdate([], { ...running, expected_shards: 3 });
  expect(afterParent).toHaveLength(1);
  expect(afterParent[0].state).toBe("running");
  expect(afterParent[0].expected_shards).toBe(3);

  const shard: JobUpdatePayload = {
    ...running,
    job_id: "shard-1",
    parent_job_id: "job",
    shard_element_id: "elem-0",
    state: "running",
  };
  const withShard = mergeCaseSnapshotJobUpdate(afterParent, shard);
  expect(withShard).toHaveLength(2);
  expect(withShard[1].parent_job_id).toBe("job");

  const done = mergeCaseSnapshotJobUpdate(withShard, { ...running, state: "done" });
  expect(done[0].state).toBe("done");
  // Late queued/running frame must never regress a terminal state.
  const noRegress = mergeCaseSnapshotJobUpdate(done, { ...running, state: "running" });
  expect(noRegress[0].state).toBe("done");

  // Out-of-order assigned frame must never regress a running job back to spinner,
  // while an orphaned disconnect transition is still allowed.
  const noSpinnerRegress = mergeCaseSnapshotJobUpdate(afterParent, { ...running, state: "assigned" });
  expect(noSpinnerRegress[0].state).toBe("running");
  const orphaned = mergeCaseSnapshotJobUpdate(afterParent, { ...running, state: "orphaned" });
  expect(orphaned[0].state).toBe("orphaned");
});

test("reconcileSnapshotJobsWithLive preserves newer WS running state and newly arrived shards", () => {
  const fetched: SnapshotJob[] = [
    {
      ...mergeCaseSnapshotJobUpdate([], { ...running, state: "queued" })[0],
      params: { a: 1 },
      analysis_params_pending: false,
    },
  ];
  const live = mergeCaseSnapshotJobUpdate(
    mergeCaseSnapshotJobUpdate([], { ...running, state: "running", started_ts: 123 }),
    { ...running, job_id: "shard-1", parent_job_id: "job", state: "running" },
  );
  const reconciled = reconcileSnapshotJobsWithLive(fetched, live);
  expect(reconciled).toHaveLength(2);
  expect(reconciled[0].state).toBe("running");
  expect(reconciled[0].params).toEqual({ a: 1 });
  expect(reconciled[0].started_ts).toBe(123);
  expect(reconciled[1].job_id).toBe("shard-1");

  // Terminal HTTP state wins over stale WS running state.
  const fetchedDone: SnapshotJob[] = [{ ...fetched[0], state: "done" }];
  const reconciledDone = reconcileSnapshotJobsWithLive(fetchedDone, live);
  expect(reconciledDone[0].state).toBe("done");
});

test("overlayCaseCanvasJobs surfaces real WS running job immediately before GET /cases catches up", () => {
  const oldTarget: CaseCanvasJob = {
    ...mergeCaseSnapshotJobUpdate([], { ...running, snapshot_id: "old-snap", job_id: "old-job", state: "done" })[0],
    snapshot_id: "old-snap",
  };
  const otherNode: CaseCanvasJob = {
    ...mergeCaseSnapshotJobUpdate([], {
      ...running,
      snapshot_id: "old-snap",
      graph_node_id: "upstream",
      job_id: "up-job",
      state: "done",
    })[0],
    snapshot_id: "old-snap",
  };
  const liveJobs = mergeCaseSnapshotJobUpdate([], { ...running, snapshot_id: "new-snap", job_id: "new-job" });

  // Before GET /cases returns new-snap, overlay replaces only target node while preserving upstream context.
  const immediate = overlayCaseCanvasJobs([oldTarget, otherNode], "new-snap", liveJobs, "old-snap", false);
  expect(immediate).toHaveLength(2);
  expect(immediate.find((j) => j.graph_node_id === "upstream")?.job_id).toBe("up-job");
  const target = immediate.find((j) => j.graph_node_id === "node");
  expect(target?.job_id).toBe("new-job");
  expect(target?.snapshot_id).toBe("new-snap");
  expect(target?.state).toBe("running");

  // Once authoritative snapshot for new-snap has loaded, baseJobs wins without duplicating.
  const authoritative = overlayCaseCanvasJobs(
    [{ ...liveJobs[0], snapshot_id: "new-snap" }],
    "new-snap",
    liveJobs,
    "new-snap",
    true,
  );
  expect(authoritative).toHaveLength(1);
  expect(authoritative[0].job_id).toBe("new-job");
});

test("resolveCaseDisplayAttempt and resolveCaseDisplayedSnapshot prevent blank flash on Fork without cross-Case bleed", () => {
  const mkSnap = (sid: string, caseId: string): SnapshotDetail => ({
    snapshot_id: sid,
    workflow_id: "work",
    case_id: caseId,
    created_ts: 1,
    graph: { nodes: [], edges: [] },
    jobs: [],
  });
  const s1 = mkSnap("snap-1", "case-a");
  const s2 = mkSnap("snap-2", "case-a");
  const sB = mkSnap("snap-b", "case-b");

  // 1. Cross-version/cross-revision Fork admitted (snapshot not published yet):
  //    keeps case-a's prior published snapshot instead of returning undefined.
  const prePublishAttempts: CaseDisplayAttemptRef[] = [
    {
      attempt_id: "att-2",
      case_id: "case-a",
      version_id: "v2",
      case_revision: "2",
      snapshot_id: null,
      state: "running",
      target_node_id: "node-2",
      snapshot_published: false,
    },
    {
      attempt_id: "att-1",
      case_id: "case-a",
      version_id: "v1",
      case_revision: "1",
      snapshot_id: "snap-1",
      state: "done",
      target_node_id: "node-1",
      snapshot_published: true,
    },
    {
      attempt_id: "att-b",
      case_id: "case-b",
      version_id: "v1",
      case_revision: "0",
      snapshot_id: "snap-b",
      state: "done",
      target_node_id: "node-1",
      snapshot_published: true,
    },
  ];
  const effPre = resolveCaseDisplayAttempt(prePublishAttempts, "case-a");
  expect(effPre?.snapshot_id).toBe("snap-1");
  expect(resolveCaseDisplayedSnapshot(prePublishAttempts, "case-a", effPre, { "snap-1": s1, "snap-b": sB }))
    .toEqual({ snapshot: s1, authoritative: true });

  // 2. Fork published snap-2, but GET /snapshots/snap-2 is still slow/in-flight (cache miss):
  //    transitional fallback keeps case-a's cached snap-1 (non-authoritative) instead of blanking.
  const publishedAttempts: CaseDisplayAttemptRef[] = [
    { ...prePublishAttempts[0], snapshot_id: "snap-2", snapshot_published: true },
    prePublishAttempts[1],
    prePublishAttempts[2],
  ];
  const effPub = resolveCaseDisplayAttempt(publishedAttempts, "case-a");
  expect(effPub?.snapshot_id).toBe("snap-2");
  expect(resolveCaseDisplayedSnapshot(publishedAttempts, "case-a", effPub, { "snap-1": s1, "snap-b": sB }))
    .toEqual({ snapshot: s1, authoritative: false });

  // Once GET /snapshots/snap-2 lands, snap-2 becomes authoritative immediately.
  expect(resolveCaseDisplayedSnapshot(publishedAttempts, "case-a", effPub, { "snap-1": s1, "snap-2": s2, "snap-b": sB }))
    .toEqual({ snapshot: s2, authoritative: true });

  // 3. Switching to a Case with no cached snapshot NEVER borrows another Case's snapshot.
  const effEmpty = resolveCaseDisplayAttempt(publishedAttempts, "case-c");
  expect(effEmpty).toBeUndefined();
  expect(resolveCaseDisplayedSnapshot(publishedAttempts, "case-c", effEmpty, { "snap-1": s1, "snap-2": s2, "snap-b": sB }))
    .toEqual({ snapshot: undefined, authoritative: false });
  // Even if case-b's snap-b is uncached, case-b NEVER borrows case-a's snap-1/snap-2.
  const effB = resolveCaseDisplayAttempt(publishedAttempts, "case-b");
  expect(resolveCaseDisplayedSnapshot(publishedAttempts, "case-b", effB, { "snap-1": s1, "snap-2": s2 }))
    .toEqual({ snapshot: undefined, authoritative: false });

  // 4. Deleted snapshot (snapshot_id=null) is never resurrected.
  const deletedAttempts: CaseDisplayAttemptRef[] = [
    { ...prePublishAttempts[0], snapshot_id: "snap-2", snapshot_published: true },
    { ...prePublishAttempts[1], snapshot_id: null, snapshot_published: true },
  ];
  expect(resolveCaseDisplayedSnapshot(deletedAttempts, "case-a", deletedAttempts[0], { "snap-1": s1 }))
    .toEqual({ snapshot: undefined, authoritative: false });
});

test("shouldIgnoreLiveCaseSnapshot rejects delayed WS frames from superseded Runs", () => {
  const attempts: CaseDisplayAttemptRef[] = [
    {
      attempt_id: "att-2",
      case_id: "case-a",
      version_id: "v2",
      case_revision: "1",
      snapshot_id: "snap-2",
      state: "running",
      target_node_id: "node-2",
      snapshot_published: true,
    },
    {
      attempt_id: "att-1",
      case_id: "case-a",
      version_id: "v1",
      case_revision: "1",
      snapshot_id: "snap-1",
      state: "done",
      target_node_id: "node-1",
      snapshot_published: true,
    },
  ];
  // Effective is snap-2: delayed WS from snap-1 must be ignored.
  expect(shouldIgnoreLiveCaseSnapshot(attempts, "case-a", "snap-1", "snap-2", "snap-2")).toBe(true);
  // Fresh WS for snap-2 is accepted.
  expect(shouldIgnoreLiveCaseSnapshot(attempts, "case-a", "snap-2", "snap-2", "snap-1")).toBe(false);
  // Ahead-of-HTTP WS for brand-new snap-3 already active: delayed WS from older known snap-2 must be ignored.
  expect(shouldIgnoreLiveCaseSnapshot(attempts, "case-a", "snap-2", "snap-2", "snap-3")).toBe(true);
  // Same-snapshot Continue frame on snap-2 is accepted.
  expect(shouldIgnoreLiveCaseSnapshot(attempts, "case-a", "snap-2", "snap-2", "snap-2")).toBe(false);
});
