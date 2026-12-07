import { describe, expect, it, vi } from "vitest";
import {
  clearActiveHandlePriorities,
  computePreviewNodeOrder,
  getActiveHandlePriority,
  PREVIEW_UNKNOWN_PRIORITY,
  PREVIEW_USER_PRIORITY,
  previewWorkPriority,
  setActiveHandlePriorities,
  sortPreviewWork,
  subscribeHandlePriorityChanges,
} from "./previewLoadOrder";

describe("computePreviewNodeOrder — downstream-to-upstream topological order", () => {
  it("orders a linear chain strictly from leaf to initial input", () => {
    const nodes = [
      { id: "input", position: { x: 0, y: 0 } },
      { id: "prep", position: { x: 200, y: 0 } },
      { id: "train", position: { x: 400, y: 0 } },
      { id: "eval", position: { x: 600, y: 0 } },
    ];
    const edges = [
      { source: "input", target: "prep" },
      { source: "prep", target: "train" },
      { source: "train", target: "eval" },
    ];
    const order = computePreviewNodeOrder(nodes, edges);
    expect(order.orderedNodeIds).toEqual(["eval", "train", "prep", "input"]);
    expect(order.depthByNodeId.get("eval")).toBe(0);
    expect(order.depthByNodeId.get("train")).toBe(1);
    expect(order.depthByNodeId.get("prep")).toBe(2);
    expect(order.depthByNodeId.get("input")).toBe(3);
  });

  it("handles fork + diamond merge and keeps early inputs behind deep branches", () => {
    const nodes = [
      { id: "root", position: { x: 0, y: 100 } },
      { id: "left", position: { x: 200, y: 0 } },
      { id: "right", position: { x: 200, y: 200 } },
      { id: "merge", position: { x: 400, y: 100 } },
      { id: "short_leaf", position: { x: 250, y: 350 } },
    ];
    const edges = [
      { source: "root", target: "left" },
      { source: "root", target: "right" },
      { source: "left", target: "merge" },
      { source: "right", target: "merge" },
      // Shortcut edge from root to a leaf must NOT promote root ahead of left/right.
      { source: "root", target: "short_leaf" },
    ];
    const order = computePreviewNodeOrder(nodes, edges);
    expect(order.depthByNodeId.get("merge")).toBe(0);
    expect(order.depthByNodeId.get("short_leaf")).toBe(0);
    expect(order.depthByNodeId.get("left")).toBe(1);
    expect(order.depthByNodeId.get("right")).toBe(1);
    expect(order.depthByNodeId.get("root")).toBe(2);
    // Rightmost leaf (x=400) before x=250 leaf; top branch (y=0) before bottom (y=200); root last.
    expect(order.orderedNodeIds).toEqual(["merge", "short_leaf", "left", "right", "root"]);
  });

  it("breaks ties within the same depth deterministically (open preview -> x desc -> y asc -> id asc)", () => {
    const nodes = [
      { id: "root", position: { x: 0, y: 0 }, previewOpen: true },
      { id: "leaf_closed_far", position: { x: 900, y: 0 }, previewOpen: false },
      { id: "leaf_open_b", position: { x: 500, y: 100 }, previewOpen: true },
      { id: "leaf_open_a", position: { x: 500, y: 100 }, previewOpen: true },
      { id: "leaf_open_top", position: { x: 500, y: 20 }, previewOpen: true },
    ];
    const edges = [
      { source: "root", target: "leaf_closed_far" },
      { source: "root", target: "leaf_open_b" },
      { source: "root", target: "leaf_open_a" },
      { source: "root", target: "leaf_open_top" },
    ];
    const order = computePreviewNodeOrder(nodes, edges);
    // Open previews at depth 0 precede closed at depth 0, and ALL depth-0 nodes precede root (depth 1).
    expect(order.orderedNodeIds).toEqual([
      "leaf_open_top",
      "leaf_open_a",
      "leaf_open_b",
      "leaf_closed_far",
      "root",
    ]);
  });

  it("treats view stickers as transparent observers without demoting terminal producers", () => {
    const nodes = [
      { id: "in", position: { x: 0, y: 0 } },
      { id: "render", position: { x: 300, y: 0 }, previewOpen: false },
      { id: "sticker", kind: "view", position: { x: 500, y: 0 } },
      { id: "other_leaf", position: { x: 400, y: 200 }, previewOpen: false },
    ];
    const edges = [
      { source: "in", target: "render" },
      { source: "render", target: "sticker" },
      { source: "in", target: "other_leaf" },
    ];
    const order = computePreviewNodeOrder(nodes, edges);
    expect(order.depthByNodeId.get("render")).toBe(0);
    expect(order.depthByNodeId.get("in")).toBe(1);
    // Render has an attached view sticker (visible preview), so it precedes closed other_leaf.
    expect(order.rankByNodeId.get("render")!).toBeLessThan(order.rankByNodeId.get("other_leaf")!);
    expect(order.rankByNodeId.get("other_leaf")!).toBeLessThan(order.rankByNodeId.get("in")!);
  });

  it("places connected leaves ahead of isolated nodes, and isolated nodes ahead of deep roots", () => {
    const nodes = [
      { id: "src", position: { x: 0, y: 0 } },
      { id: "dst", position: { x: 300, y: 0 } },
      { id: "solo", position: { x: 900, y: 0 }, previewOpen: true },
    ];
    const edges = [{ source: "src", target: "dst" }];
    const order = computePreviewNodeOrder(nodes, edges);
    expect(order.orderedNodeIds).toEqual(["dst", "solo", "src"]);
  });

  it("handles cycles, cycles with exit edges, self-loops, duplicates, and dangling edges safely", () => {
    const nodes = [
      { id: "in", position: { x: 0, y: 0 } },
      { id: "out", position: { x: 200, y: 0 } },
      { id: "cyc_a", position: { x: 100, y: 200 } },
      { id: "cyc_b", position: { x: 250, y: 200 } },
      { id: "exit_cyc_1", position: { x: 100, y: 400 } },
      { id: "exit_cyc_2", position: { x: 250, y: 400 } },
      { id: "exit_sink", position: { x: 400, y: 400 } },
    ];
    const edges = [
      { source: "in", target: "out" },
      { source: "in", target: "out" }, // duplicate
      { source: "out", target: "out" }, // self-loop
      { source: "ghost", target: "out" }, // dangling source
      { source: "out", target: "missing" }, // dangling target
      { source: "cyc_a", target: "cyc_b" }, // pure closed cycle
      { source: "cyc_b", target: "cyc_a" },
      { source: "exit_cyc_1", target: "exit_cyc_2" }, // cycle with exit
      { source: "exit_cyc_2", target: "exit_cyc_1" },
      { source: "exit_cyc_2", target: "exit_sink" },
    ];
    const order = computePreviewNodeOrder(nodes, edges);
    expect(order.orderedNodeIds).toHaveLength(nodes.length);
    // Healthy sinks load first
    expect(order.depthByNodeId.get("out")).toBe(0);
    expect(order.depthByNodeId.get("exit_sink")).toBe(0);
    // Cycle with exit resolves finite depths backwards from exit_sink
    expect(order.depthByNodeId.get("exit_cyc_2")).toBe(1);
    expect(order.depthByNodeId.get("exit_cyc_1")).toBe(2);
    // Pure closed cycle loads after acyclic + exit-resolved depths, never hangs or drops
    const pureCycleDepth = order.depthByNodeId.get("cyc_a")!;
    expect(pureCycleDepth).toBeGreaterThan(order.depthByNodeId.get("exit_cyc_1")!);
    expect(order.depthByNodeId.get("cyc_b")).toBe(pureCycleDepth);
  });

  it("sorts preview work downstream-first, parents before shards, and unknown nodes last", () => {
    const order = computePreviewNodeOrder(
      [
        { id: "root", position: { x: 0, y: 0 } },
        { id: "leaf", position: { x: 300, y: 0 } },
      ],
      [{ source: "root", target: "leaf" }],
    );
    const work = [
      { graphNodeId: "unknown", portName: "x", handleId: "h-u" },
      { graphNodeId: "root", portName: "out", handleId: "h-r-s0", elementId: "0" },
      { graphNodeId: "root", portName: "out", handleId: "h-r" },
      { graphNodeId: "leaf", portName: "out", handleId: "h-l-s0", elementId: "0" },
      { graphNodeId: "leaf", portName: "out", handleId: "h-l" },
    ];
    const sorted = sortPreviewWork(work, order);
    expect(sorted.map((w) => w.handleId)).toEqual([
      "h-l",
      "h-l-s0",
      "h-r",
      "h-r-s0",
      "h-u",
    ]);
    expect(previewWorkPriority(work[0], order)).toBe(PREVIEW_UNKNOWN_PRIORITY);
  });

  it("publishes active handle priorities and notifies subscribers on updates", () => {
    clearActiveHandlePriorities();
    const onChange = vi.fn();
    const unsub = subscribeHandlePriorityChanges(onChange);
    setActiveHandlePriorities([
      ["h-leaf", 0],
      ["h-root", 10],
      ["h-leaf", 5], // keep higher-priority (smaller) value on duplicate
    ]);
    expect(onChange).toHaveBeenCalledTimes(1);
    expect(getActiveHandlePriority("h-leaf")).toBe(0);
    expect(getActiveHandlePriority("h-root")).toBe(10);
    expect(getActiveHandlePriority("h-missing")).toBe(PREVIEW_USER_PRIORITY);
    unsub();
    clearActiveHandlePriorities();
  });
});
