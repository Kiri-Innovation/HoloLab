import { describe, expect, it } from "vitest";
import { formatCaseAttemptLabel, isPendingSyncAttempt } from "./caseSyncStatus";

describe("caseSyncStatus", () => {
  it("labels auto-created shared-canvas sync runs honestly as pending with inherited upstream count", () => {
    const syncedWithUpstream = {
      state: "pending",
      mode: "sync",
      target_node_id: null,
      provenance: "inherited" as const,
      inherited_nodes: 5,
      executed_nodes: 0,
    };
    expect(isPendingSyncAttempt(syncedWithUpstream)).toBe(true);
    const label = formatCaseAttemptLabel(syncedWithUpstream);
    expect(label).toBe("待运行 · 已继承上游 (5)");
    expect(label).not.toContain("完成");
    expect(label).not.toContain("整格继承");
  });

  it("labels auto-created sync runs without upstream history as plain pending", () => {
    const emptySync = {
      state: "pending",
      mode: "sync",
      target_node_id: null,
      provenance: null,
      inherited_nodes: 0,
      executed_nodes: 0,
    };
    expect(isPendingSyncAttempt(emptySync)).toBe(true);
    expect(formatCaseAttemptLabel(emptySync)).toBe("待运行");
  });

  it("preserves existing labels for done manual and whole-graph runs", () => {
    expect(
      formatCaseAttemptLabel({
        state: "done",
        mode: "manual",
        target_node_id: "nmwyi8fssh",
        provenance: "mixed",
        inherited_nodes: 5,
        executed_nodes: 1,
      }),
    ).toBe("单节点完成 · nmwyi8fssh · 部分继承 (5) · 执行 (1)");
    expect(
      formatCaseAttemptLabel({
        state: "done",
        mode: "incremental",
        target_node_id: null,
        provenance: "inherited",
        inherited_nodes: 6,
        executed_nodes: 0,
      }),
    ).toBe("完成 · 整格继承 (6)");
  });
});
