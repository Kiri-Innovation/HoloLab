import { describe, expect, it } from "vitest";
import { attemptRevision, resolveCaseCanvasState } from "./Cases";

type TestAttempt = Parameters<typeof resolveCaseCanvasState>[0][number];

function makeAttempt(overrides: Partial<TestAttempt>): TestAttempt {
  return {
    attempt_id: "att-1",
    case_id: "default",
    version_id: "c9cf234a00000000",
    batch_id: "batch-1",
    case_revision: "0",
    lineage_revision: "0",
    snapshot_id: "snap-1",
    state: "done",
    error: null,
    target_node_id: "nmwyi447n8",
    snapshot_published: true,
    provenance: "executed",
    inherited_nodes: 0,
    executed_nodes: 1,
    ...overrides,
  };
}

describe("resolveCaseCanvasState & attemptRevision", () => {
  it("preserves prior published snapshot as usable cross-version baseline when revision matches after a new-version preflight failure", () => {
    const attempts = [
      makeAttempt({
        attempt_id: "14fb5651",
        case_id: "default",
        version_id: "2121356200000000",
        case_revision: "0",
        lineage_revision: "0",
        snapshot_id: null,
        snapshot_published: false,
        state: "failed",
        target_node_id: "nmwyi58br9",
        error: "上游节点 nmwyi447n8 的 capture 没有可用结果。",
      }),
      makeAttempt({
        attempt_id: "b9627aa2",
        case_id: "default",
        version_id: "c9cf234a00000000",
        case_revision: "28b7d609deadbeef",
        lineage_revision: "0",
        snapshot_id: "a2b7b4fa",
        snapshot_published: true,
        state: "failed",
        target_node_id: "nmwyi58br9",
      }),
    ];
    const state = resolveCaseCanvasState(attempts, "default");
    expect(state.latest?.attempt_id).toBe("14fb5651");
    expect(state.effective?.snapshot_id).toBe("a2b7b4fa");
    expect(state.preservedHistorical).toBe(false);
    expect(state.unpublishedFailure?.attempt_id).toBe("14fb5651");
    expect(state.unpublishedFailure?.error).toContain("上游节点 nmwyi447n8");
  });

  it("preserves prior published snapshot as usable baseline when Case variable revision changed after a failed downstream run", () => {
    const attempts = [
      makeAttempt({
        attempt_id: "new-ver-rev1-fail",
        case_id: "default",
        version_id: "2121356200000000",
        case_revision: "1",
        lineage_revision: "1",
        snapshot_id: null,
        snapshot_published: false,
        state: "failed",
        target_node_id: "nmwyi58br9",
        error: "upstream missing for rev 1",
      }),
      makeAttempt({
        attempt_id: "old-ver-rev0-done",
        case_id: "default",
        version_id: "c9cf234a00000000",
        case_revision: "0",
        lineage_revision: "0",
        snapshot_id: "a2b7b4fa",
        snapshot_published: true,
        state: "done",
      }),
    ];
    const state = resolveCaseCanvasState(attempts, "default");
    expect(state.effective?.snapshot_id).toBe("a2b7b4fa");
    expect(state.preservedHistorical).toBe(false);
    expect(state.unpublishedFailure?.attempt_id).toBe("new-ver-rev1-fail");
  });

  it("never leaks snapshots across different Cases", () => {
    const attempts = [
      makeAttempt({
        attempt_id: "other-case-done",
        case_id: "case-other",
        version_id: "2121356200000000",
        snapshot_id: "snap-other",
        state: "done",
      }),
      makeAttempt({
        attempt_id: "selected-failed",
        case_id: "case-selected",
        version_id: "2121356200000000",
        snapshot_id: null,
        snapshot_published: false,
        state: "failed",
        error: "missing upstream",
      }),
    ];
    const state = resolveCaseCanvasState(attempts, "case-selected");
    expect(state.effective).toBeUndefined();
    expect(state.preservedHistorical).toBe(false);
    expect(state.unpublishedFailure?.attempt_id).toBe("selected-failed");
  });

  it("matches pre-migration and post-migration revisions via lineage_revision within the same version", () => {
    const preMigration = makeAttempt({
      attempt_id: "pre",
      case_id: "default",
      version_id: "c9cf234a00000000",
      case_revision: "28b7d609deadbeef",
      lineage_revision: "0",
      snapshot_id: "0e06419c",
      snapshot_published: true,
    });
    const postMigrationFailed = makeAttempt({
      attempt_id: "post-fail",
      case_id: "default",
      version_id: "c9cf234a00000000",
      case_revision: "0",
      lineage_revision: "0",
      snapshot_id: null,
      snapshot_published: false,
      state: "failed",
      target_node_id: "nmwyi58br9",
      error: "preflight failed",
    });
    expect(attemptRevision(preMigration)).toBe("0");
    const state = resolveCaseCanvasState([postMigrationFailed, preMigration], "default");
    expect(state.effective?.snapshot_id).toBe("0e06419c");
    expect(state.preservedHistorical).toBe(false);
    expect(state.unpublishedFailure?.attempt_id).toBe("post-fail");
  });

  it("preserves same-version baseline as usable (not globally historical) when Case variable revision changed", () => {
    const oldRev = makeAttempt({
      attempt_id: "rev0",
      case_id: "default",
      version_id: "v1",
      case_revision: "0",
      lineage_revision: "0",
      snapshot_id: "snap-rev0",
    });
    const newRevFail = makeAttempt({
      attempt_id: "rev1-fail",
      case_id: "default",
      version_id: "v1",
      case_revision: "1",
      lineage_revision: "1",
      snapshot_id: null,
      snapshot_published: false,
      state: "failed",
      error: "upstream missing for rev 1",
    });
    const state = resolveCaseCanvasState([newRevFail, oldRev], "default");
    expect(state.effective?.snapshot_id).toBe("snap-rev0");
    expect(state.preservedHistorical).toBe(false);
    expect(state.unpublishedFailure?.attempt_id).toBe("rev1-fail");
  });

  it("clears failure banner and historical flag once a new snapshot is published", () => {
    const published = makeAttempt({
      attempt_id: "7336f97b",
      case_id: "default",
      version_id: "2121356200000000",
      snapshot_id: "60d57343",
      snapshot_published: true,
      state: "done",
    });
    const prevFail = makeAttempt({
      attempt_id: "14fb5651",
      case_id: "default",
      version_id: "2121356200000000",
      snapshot_id: null,
      snapshot_published: false,
      state: "failed",
      error: "old failure",
    });
    const state = resolveCaseCanvasState([published, prevFail], "default");
    expect(state.effective?.snapshot_id).toBe("60d57343");
    expect(state.preservedHistorical).toBe(false);
    expect(state.unpublishedFailure).toBeUndefined();
  });
});
