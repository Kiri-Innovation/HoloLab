import { describe, expect, it } from "vitest";
import type { CatalogPack, GraphEdge, GraphNode } from "../wire";
import { duplicateInputs, duplicateNode, hydrateDraftEdge, serializeDraftEdge } from "./nodeDuplicate";

describe("node duplicate", () => {
  it("copies editable algorithm configuration, selects the duplicate, and excludes execution results", () => {
    const source = { id: "original", type: "algorithm", position: { x: 10, y: 20 }, data: {
      pack: { name: "scope/demo", version: "1", manifest_hash: "hash" }, assigned_node_id: "gpu-a",
      params: { steps: 20 }, port_values: { seed: 7 }, arrayed_toggle: true, param_bindings: { steps: "count" },
      runtime: { state: "done", job_id: "job" }, previews: { out: { handle_id: "handle" } }, previewOpen: "out",
    } } as never;
    const copied = duplicateNode(source, "duplicate");
    expect(copied).toMatchObject({ id: "duplicate", selected: true, position: { x: 34, y: 44 }, data: { assigned_node_id: "gpu-a", params: { steps: 20 }, port_values: { seed: 7 }, arrayed_toggle: true } });
    expect(copied.data).not.toHaveProperty("runtime");
    expect(copied.data).not.toHaveProperty("previews");
    expect(copied.data).not.toHaveProperty("previewOpen");
  });

  it("ignores invalid edges and preserves the first valid wire's extensions", () => {
    const definition = { tags: ["image"], storage: "file" };
    const pack = {
      name: "demo", version: "1", inputs: { in: definition }, outputs: { out: definition },
    } as unknown as CatalogPack;
    const edge = (id: string, source = "upstream", sourceHandle = "out"): GraphEdge => ({
      id, source, sourceHandle, target: "original", targetHandle: "in",
    });
    const valid = { ...edge("valid"), annotation: { priority: [1, 2] }, extension: null };
    const edges = [
      edge("self", "original"), edge("missing", "missing"), edge("bad-port", "upstream", "bad"),
      valid, edge("duplicate"), { ...edge("outbound", "original"), target: "upstream" },
    ];
    const context = {
      edges, catalogByKey: new Map([["demo@1", pack]]),
      nodes: ["original", "upstream"].map(id => ({ id, algorithm_name: "demo", algorithm_version: "1" }) as GraphNode),
    };
    const copies = duplicateInputs("original", "copy", edges.map(hydrateDraftEdge), context, new Set(), () => "new-edge");
    expect(copies.map(serializeDraftEdge)).toEqual([{ ...valid, id: "new-edge", target: "copy" }]);
    expect(serializeDraftEdge(hydrateDraftEdge(valid))).toEqual(valid);
  });
});
