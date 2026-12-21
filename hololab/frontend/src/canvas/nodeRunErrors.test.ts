import { describe, expect, it } from "vitest";
import {
  formatUnpublishedAttemptError,
  reconcileTrackedCaseAttempts,
  type AttemptForTracking,
  type TrackedCaseRun,
} from "./nodeRunErrors";

function makeAttempt(overrides: Partial<AttemptForTracking>): AttemptForTracking {
  return {
    attempt_id: "att-1",
    case_id: "default",
    batch_id: "batch-1",
    snapshot_id: null,
    state: "failed",
    error: "上游节点 nmwyi447n8 的 capture 没有可用结果。",
    target_node_id: "nmwyi58br9",
    ...overrides,
  };
}

describe("nodeRunErrors.reconcileTrackedCaseAttempts", () => {
  it("never replays historical failed attempts loaded on page refresh", () => {
    const tracked = new Map<string, TrackedCaseRun>();
    const handled = new Set<string>();
    const res = reconcileTrackedCaseAttempts(
      tracked,
      [makeAttempt({ attempt_id: "old-db-fail", batch_id: "old-batch" })],
      handled,
      "wf-1",
      "default",
    );
    expect(res.nodeErrors).toEqual([]);
    expect(res.wholeGraphErrors).toEqual([]);
    expect(res.changed).toBe(false);
  });

  it("emits a node-anchored error once when a session-initiated async single-node run fails preflight", () => {
    const tracked = new Map<string, TrackedCaseRun>([
      [
        "batch-1::default",
        {
          workflowId: "wf-1",
          caseId: "default",
          nodeId: "nmwyi58br9",
          batchId: "batch-1",
          attemptId: "att-1",
          createdAt: 1000,
        },
      ],
    ]);
    const handled = new Set<string>();

    // Still queued/running -> wait without emitting.
    const pending = reconcileTrackedCaseAttempts(
      tracked,
      [makeAttempt({ state: "running", error: null })],
      handled,
      "wf-1",
      "default",
      1500,
    );
    expect(pending.nodeErrors).toEqual([]);
    expect(tracked.size).toBe(1);

    // Terminal unpublished failure -> emit once and retire.
    const failed = reconcileTrackedCaseAttempts(
      tracked,
      [makeAttempt({ state: "failed" })],
      handled,
      "wf-1",
      "default",
      2000,
    );
    expect(failed.changed).toBe(true);
    expect(failed.nodeErrors).toEqual([
      {
        workflowId: "wf-1",
        caseId: "default",
        nodeId: "nmwyi58br9",
        attemptId: "att-1",
        message: "上游节点 nmwyi447n8 的 capture 没有可用结果。",
      },
    ]);
    expect(tracked.size).toBe(0);

    // Subsequent polls with the same attempt never re-emit (deduplicated).
    const replay = reconcileTrackedCaseAttempts(
      tracked,
      [makeAttempt({ state: "failed" })],
      handled,
      "wf-1",
      "default",
      3000,
    );
    expect(replay.nodeErrors).toEqual([]);
  });

  it("isolates concurrent nodes so only failing nodes emit errors under their own buttons", () => {
    const tracked = new Map<string, TrackedCaseRun>([
      [
        "b-ok::default",
        {
          workflowId: "wf-1",
          caseId: "default",
          nodeId: "node-a",
          batchId: "b-ok",
          createdAt: 1000,
        },
      ],
      [
        "b-fail::default",
        {
          workflowId: "wf-1",
          caseId: "default",
          nodeId: "node-b",
          batchId: "b-fail",
          createdAt: 1000,
        },
      ],
    ]);
    const handled = new Set<string>();
    const res = reconcileTrackedCaseAttempts(
      tracked,
      [
        makeAttempt({
          attempt_id: "att-ok",
          batch_id: "b-ok",
          target_node_id: "node-a",
          state: "done",
          snapshot_id: "snap-ok",
          error: null,
        }),
        makeAttempt({
          attempt_id: "att-fail",
          batch_id: "b-fail",
          target_node_id: "node-b",
          state: "failed",
          snapshot_id: null,
          error: "节点 B 缺少上游输入",
        }),
      ],
      handled,
      "wf-1",
      "default",
      2000,
    );
    expect(res.nodeErrors).toHaveLength(1);
    expect(res.nodeErrors[0].nodeId).toBe("node-b");
    expect(res.nodeErrors[0].message).toBe("节点 B 缺少上游输入");
    expect(tracked.size).toBe(0);
  });

  it("suppresses error emission if the user switched to another Case while the run was in flight", () => {
    const tracked = new Map<string, TrackedCaseRun>([
      [
        "b-case-a::case-a",
        {
          workflowId: "wf-1",
          caseId: "case-a",
          nodeId: "nmwyi58br9",
          batchId: "b-case-a",
          createdAt: 1000,
        },
      ],
    ]);
    const handled = new Set<string>();
    const res = reconcileTrackedCaseAttempts(
      tracked,
      [makeAttempt({ attempt_id: "att-a", batch_id: "b-case-a", case_id: "case-a", state: "failed" })],
      handled,
      "wf-1",
      "case-b",
      2000,
    );
    expect(res.nodeErrors).toEqual([]);
    expect(tracked.size).toBe(0);
    expect(handled.has("att-a")).toBe(true);
  });

  it("routes unpublished whole-graph Case failures to wholeGraphErrors instead of swallowing them", () => {
    const tracked = new Map<string, TrackedCaseRun>([
      [
        "b-graph::default",
        {
          workflowId: "wf-1",
          caseId: "default",
          nodeId: null,
          batchId: "b-graph",
          createdAt: 1000,
        },
      ],
    ]);
    const handled = new Set<string>();
    const res = reconcileTrackedCaseAttempts(
      tracked,
      [
        makeAttempt({
          attempt_id: "att-graph",
          batch_id: "b-graph",
          target_node_id: null,
          state: "failed",
          snapshot_id: null,
          error: "计算节点离线",
        }),
      ],
      handled,
      "wf-1",
      "default",
      2000,
    );
    expect(res.nodeErrors).toEqual([]);
    expect(res.wholeGraphErrors).toEqual([
      {
        workflowId: "wf-1",
        caseId: "default",
        attemptId: "att-graph",
        message: "计算节点离线",
      },
    ]);
  });

  it("formats fallback text cleanly when an unpublished terminal attempt has no error string", () => {
    expect(formatUnpublishedAttemptError({ state: "failed", error: null })).toBe("运行失败（未生成快照）");
    expect(formatUnpublishedAttemptError({ state: "cancelled", error: "" })).toBe("运行已取消（未生成快照）");
  });
});
