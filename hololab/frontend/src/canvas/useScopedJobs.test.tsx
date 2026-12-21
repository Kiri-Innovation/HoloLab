import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { mergeScopedJobUpdate, reconcileScopedRowsWithLive, type ScopedJobsContext } from "./useScopedJobs";
import { aggregateGroupState, RecentJobsPanel, type RecentJobRow } from "./RecentJobsPanel";
import { RunsPanel } from "./RunsPanel";
import { ScopeFilter } from "./ScopeFilter";
import type { JobUpdatePayload } from "../wire";

function makePayload(overrides: Partial<JobUpdatePayload> = {}): JobUpdatePayload {
  return {
    job_id: "j-1",
    state: "running",
    workflow_id: "wf-1",
    algorithm_name: "demo-algo",
    algorithm_version: "0.1.0",
    graph_node_id: "n1",
    snapshot_id: "snap-a",
    case_id: "case-a",
    ...overrides,
  };
}

function makeRow(overrides: Partial<RecentJobRow> = {}): RecentJobRow {
  return {
    job_id: "j-1",
    snapshot_id: "snap-a",
    case_id: "case-a",
    algorithm_name: "demo-algo",
    algorithm_version: "0.1.0",
    state: "done",
    graph_node_id: "n1",
    progress: null,
    created_ts: 1000,
    updated_ts: 1005,
    started_ts: 1001,
    parent_job_id: null,
    shard_element_id: null,
    expected_shards: null,
    shard_element_ids: null,
    fail_reason: null,
    ...overrides,
  };
}

describe("mergeScopedJobUpdate", () => {
  it("rejects cross-workflow updates in both scopes", () => {
    const base: Record<string, RecentJobRow> = {};
    const p = makePayload({ workflow_id: "wf-other" });
    expect(mergeScopedJobUpdate(base, p, { workflowId: "wf-1", scope: "all", selectedCaseId: "case-a" })).toBe(base);
    expect(mergeScopedJobUpdate(base, p, { workflowId: "wf-1", scope: "case", selectedCaseId: "case-a" })).toBe(base);
  });

  it("isolates active Case from other Cases and legacy runs in case scope", () => {
    const ctx: ScopedJobsContext = { workflowId: "wf-1", scope: "case", selectedCaseId: "case-a" };
    const base: Record<string, RecentJobRow> = {};

    // Other case rejected
    expect(mergeScopedJobUpdate(base, makePayload({ job_id: "j-b", case_id: "case-b" }), ctx)).toBe(base);
    // Unrelated legacy rejected
    expect(mergeScopedJobUpdate(base, makePayload({ job_id: "j-leg", case_id: null }), ctx)).toBe(base);
    // Matching case accepted
    const withParent = mergeScopedJobUpdate(
      base,
      makePayload({ job_id: "p-1", case_id: "case-a", expected_shards: 2 }),
      ctx,
      2000,
    );
    expect(withParent["p-1"]?.case_id).toBe("case-a");
    expect(withParent["p-1"]?.expected_shards).toBe(2);

    // Shard whose parent is already in active Case is accepted even if case_id is omitted
    const withShard = mergeScopedJobUpdate(
      withParent,
      makePayload({ job_id: "sh-1", parent_job_id: "p-1", shard_element_id: "e0", case_id: null }),
      ctx,
      2001,
    );
    expect(withShard["sh-1"]?.parent_job_id).toBe("p-1");
  });

  it("accepts all Cases and legacy jobs in workflow-all scope and preserves attribution", () => {
    const ctx: ScopedJobsContext = { workflowId: "wf-1", scope: "all", selectedCaseId: "case-a" };
    let map: Record<string, RecentJobRow> = {};
    map = mergeScopedJobUpdate(map, makePayload({ job_id: "j-a", case_id: "case-a" }), ctx, 10);
    map = mergeScopedJobUpdate(map, makePayload({ job_id: "j-b", case_id: "case-b" }), ctx, 11);
    map = mergeScopedJobUpdate(map, makePayload({ job_id: "j-leg", case_id: null }), ctx, 12);
    expect(Object.keys(map)).toEqual(["j-a", "j-b", "j-leg"]);
    expect(map["j-a"].case_id).toBe("case-a");
    expect(map["j-b"].case_id).toBe("case-b");
    expect(map["j-leg"].case_id).toBeNull();
  });

  it("never regresses running state or progress backwards on delayed WS or HTTP refresh", () => {
    const ctx: ScopedJobsContext = { workflowId: "wf-1", scope: "case", selectedCaseId: "case-a" };
    let map: Record<string, RecentJobRow> = {};
    map = mergeScopedJobUpdate(
      map,
      makePayload({ job_id: "j-1", state: "running", progress: { current: 5, total: 10 }, started_ts: 100 }),
      ctx,
      200,
    );
    // Delayed assigned frame must not flip back to waiting spinner.
    const afterDelayed = mergeScopedJobUpdate(map, makePayload({ job_id: "j-1", state: "assigned" }), ctx, 201);
    expect(afterDelayed["j-1"].state).toBe("running");
    // Stale HTTP refresh with assigned/older progress must keep live running state & progress.
    const fetched: Record<string, RecentJobRow> = {
      "j-1": makeRow({ job_id: "j-1", state: "assigned", progress: { current: 3, total: 10 }, started_ts: null }),
    };
    const reconciled = reconcileScopedRowsWithLive(fetched, map);
    expect(reconciled["j-1"].state).toBe("running");
    expect(reconciled["j-1"].progress).toEqual({ current: 5, total: 10 });
    expect(reconciled["j-1"].started_ts).toBe(100);
  });
});

describe("aggregateGroupState — fan-out progress stability", () => {
  it("preserves waiting before first shard starts, then stays running across inter-shard handoffs", () => {
    const parent = makeRow({ job_id: "p-1", state: "running", expected_shards: 3, started_ts: 100 });
    expect(aggregateGroupState(parent, [])).toBe("pending");
    const s0Assigned = makeRow({ job_id: "s0", parent_job_id: "p-1", state: "assigned", started_ts: null });
    const s1Pending = makeRow({ job_id: "s1", parent_job_id: "p-1", state: "pending", started_ts: null });
    expect(aggregateGroupState(parent, [s0Assigned, s1Pending])).toBe("assigned");

    const s0Done = makeRow({ job_id: "s0", parent_job_id: "p-1", state: "done", started_ts: 105 });
    const s1Assigned = makeRow({ job_id: "s1", parent_job_id: "p-1", state: "assigned", started_ts: null });
    expect(aggregateGroupState(parent, [s0Done, s1Assigned])).toBe("running");

    const s1Done = makeRow({ job_id: "s1", parent_job_id: "p-1", state: "done", started_ts: 110 });
    expect(aggregateGroupState(parent, [s0Done, s1Done])).toBe("running");

    const failedParent = makeRow({ job_id: "p-1", state: "failed", expected_shards: 3, started_ts: 100 });
    expect(aggregateGroupState(failedParent, [s0Done, s1Pending])).toBe("failed");
  });
});

describe("RecentJobsPanel scope UI", () => {
  const hadWindow = "window" in globalThis;
  const prevWindow = (globalThis as { window?: unknown }).window;

  beforeEach(() => {
    if (!hadWindow) {
      (globalThis as { window?: unknown }).window = {};
    }
  });

  afterEach(() => {
    if (!hadWindow) {
      delete (globalThis as { window?: unknown }).window;
    } else {
      (globalThis as { window?: unknown }).window = prevWindow;
    }
  });

  it("renders scope toggle, Case vs legacy badges in all mode, and grouped fan-out count", () => {
    const jobs = [
      makeRow({ job_id: "p-1", case_id: "case-a", expected_shards: 2, created_ts: 200 }),
      makeRow({ job_id: "sh-1", case_id: "case-a", parent_job_id: "p-1", shard_element_id: "e0", created_ts: 201 }),
      makeRow({ job_id: "sh-2", case_id: "case-a", parent_job_id: "p-1", shard_element_id: "e1", created_ts: 202 }),
      makeRow({ job_id: "j-leg", case_id: null, created_ts: 100 }),
    ];
    const html = renderToStaticMarkup(
      <RecentJobsPanel
        jobs={jobs}
        onSelectGraphNode={() => {}}
        currentWorkflowId="wf-1"
        scoped
        scope="all"
        onScopeChange={() => {}}
        selectedCaseId="case-a"
        selectedCaseName="Case Alpha"
        caseNames={{ "case-a": "Case Alpha" }}
      />,
    );
    expect(html).toContain('data-hl-scope-toggle="jobs"');
    expect(html).toContain('data-hl-scope="all"');
    expect(html).toContain('data-hl-jobs-count="2"');
    expect(html).not.toContain("Recent jobs");
    expect(html).toContain('data-hl-job-case-badge="case-a"');
    expect(html).toContain("Case Alpha");
    expect(html).toContain('data-hl-job-legacy=""');
    expect(html).toContain("无 Case");
  });

  it("renders empty state with quick switch to workflow-all in case mode", () => {
    const html = renderToStaticMarkup(
      <RecentJobsPanel
        jobs={[]}
        onSelectGraphNode={() => {}}
        currentWorkflowId="wf-1"
        scoped
        scope="case"
        onScopeChange={() => {}}
        selectedCaseId="case-c"
        selectedCaseName="Case C"
        caseNames={{ "case-c": "Case C" }}
      />,
    );
    expect(html).toContain('data-hl-jobs-empty="case"');
    expect(html).toContain("当前 Case（Case C）暂无任务。");
    expect(html).toContain("查看本工作流全部");
  });

  it("disables case option when no Case is available yet", () => {
    const html = renderToStaticMarkup(
      <ScopeFilter
        panel="runs"
        scope="all"
        onChange={() => {}}
        caseAvailable={false}
        ariaLabel="Runs 筛选范围"
      />,
    );
    expect(html).toContain('data-hl-scope-toggle="runs"');
    expect(html).toContain('data-hl-scope-option="case" disabled=""');
    expect(html).toContain('aria-pressed="true" data-hl-scope-option="all"');
  });

  it("renders RunsPanel single-row header with scope toggle and ghost refresh icon button, omitting Run history label", () => {
    const html = renderToStaticMarkup(
      <RunsPanel
        workflowId="wf-1"
        onOpenSnapshot={() => {}}
        currentSnapshotId={null}
        caseRuns={[]}
        caseNames={{ "case-a": "Case Alpha" }}
        selectedCaseId="case-a"
        selectedCaseName="Case Alpha"
      />,
    );
    expect(html).toContain("hl-panel-header hl-runs-header");
    expect(html).toContain('data-hl-scope-toggle="runs"');
    expect(html).toContain("hl-icon-button hl-button--ghost hl-runs-refresh");
    expect(html).toContain('data-hl-runs-refresh=""');
    expect(html).toContain('aria-label="刷新"');
    expect(html).not.toContain("Run history");
    expect(html).not.toContain(">Refresh<");
    expect(html).not.toContain("hl-runs-scope-bar");
  });
});
