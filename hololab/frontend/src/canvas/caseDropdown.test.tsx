import { describe, expect, it } from "vitest";
import { ApiError } from "../api";
import { formatCaseError } from "./caseErrors";
import { computeReorderedIds } from "./CaseDropdown";

describe("CaseDropdown reorder helpers and error formatting", () => {
  it("computes reordered IDs accurately for before/after drop placements", () => {
    const ids = ["default", "c1", "c2", "c3"];
    expect(computeReorderedIds(ids, "c3", "default", "before")).toEqual([
      "c3",
      "default",
      "c1",
      "c2",
    ]);
    expect(computeReorderedIds(ids, "c1", "c3", "after")).toEqual([
      "default",
      "c2",
      "c3",
      "c1",
    ]);
    expect(computeReorderedIds(ids, "c2", "c1", "before")).toEqual([
      "default",
      "c2",
      "c1",
      "c3",
    ]);
    // Unknown dragged or target ID is a safe no-op.
    expect(computeReorderedIds(ids, "missing", "c1", "before")).toEqual(ids);
    expect(computeReorderedIds(ids, "c1", "missing", "after")).toEqual(ids);
  });

  it("formats Chinese messages for delete and reorder failures", () => {
    const del409 = formatCaseError(new ApiError(409, "Cannot delete the default Case"), "delete");
    expect(del409).toContain("删除 Case 失败");
    expect(del409).toContain("HTTP 409");
    expect(del409).toContain("Cannot delete the default Case");

    const reorder409 = formatCaseError(new ApiError(409, "Case order changed"), "reorder");
    expect(reorder409).toContain("调整 Case 顺序失败");
    expect(reorder409).toContain("HTTP 409");

    const offlineDel = formatCaseError(new TypeError("Failed to fetch"), "delete", { connected: false });
    expect(offlineDel).toContain("删除 Case 失败");
    expect(offlineDel).toContain("断开连接");
  });
});
