import { describe, it, expect } from "vitest";
import { applyOps, diffDocument, type DocumentState } from "./workflowPatch";
const make = (): DocumentState => ({
  name: "one",
  graph: {
    nodes: [
      {
        id: "a",
        algorithm_name: "p",
        algorithm_version: "1",
        params: { x: 1, y: 1 },
        position: { x: 0, y: 0 },
        assigned_node_id: null,
      },
    ],
    edges: [],
  },
});
describe("workflow element patches", () => {
  it("preserves remote fields when rebasing same-node parameter edits", () => {
    const before = make(),
      local = make(),
      remote = make();
    local.graph.nodes[0].params = { x: 2, y: 1 };
    remote.graph.nodes[0].params = { x: 1, y: 3 };
    const ops = diffDocument(before, local);
    expect(ops).toEqual([
      {
        op: "node.map.set",
        id: "a",
        field: "params",
        key: "x",
        value: 2,
        remove: false,
      },
    ]);
    expect(applyOps(remote, ops).graph.nodes[0].params).toEqual({ x: 2, y: 3 });
  });
  it("roundtrips every persisted canvas field and graph mutation", () => {
    const before = make(),
      after = make();
    after.name = "renamed";
    Object.assign(after.graph.nodes[0], {
      position: { x: 5, y: 7 },
      params: { z: 9 },
      param_bindings: { z: "v" },
      port_values: { in: 1 },
      local_params: ["z"],
      device: "gpu",
      assigned_node_id: "device",
      arrayed_toggle: true,
      parallelism: 3,
      title: "title",
      preview_open: "out",
      comment: "多行备注\n第二行",
      code_identity: { manifest_hash: "h" },
    });
    after.graph.variables = { v: { type: "int", default: 1 } };
    after.graph.variable_values = { v: 4 };
    after.graph.pinned_params = { a: ["z"] };
    after.graph.nodes.push({
      id: "b",
      kind: "view",
      view_type: "artifact-preview",
      title: "visualize",
    } as any);
    after.graph.edges.push({
      id: "e",
      source: "a",
      sourceHandle: "out",
      target: "b",
      targetHandle: "in",
    });
    expect(applyOps(before, diffDocument(before, after))).toEqual(after);
  });
  it("deleting nodes removes incident edges and does not resurrect remote-deleted nodes", () => {
    const before = make();
    before.graph.edges = [
      {
        id: "e",
        source: "a",
        sourceHandle: "o",
        target: "a",
        targetHandle: "i",
      },
    ];
    expect(applyOps(before, [{ op: "node.remove", id: "a" }]).graph).toEqual({
      nodes: [],
      edges: [],
    });
    expect(
      applyOps(
        { name: "x", graph: { nodes: [], edges: [] } },
        diffDocument(make(), {
          ...make(),
          name: "x",
          graph: {
            nodes: [{ ...make().graph.nodes[0], params: { x: 2 } }],
            edges: [],
          },
        }),
      ).graph.nodes,
    ).toEqual([]);
  });

  it("treats omitted VariableDeclaration default and default: null as equal without masking real null edits", () => {
    const base: DocumentState = {
      name: "vars",
      graph: {
        nodes: [
          {
            id: "a",
            algorithm_name: "p",
            algorithm_version: "1",
            params: { x: 1 },
            port_values: {},
            position: { x: 0, y: 0 },
            assigned_node_id: null,
          },
        ],
        edges: [],
        variables: {
          interval_start: { type: "float", description: "", default: null },
          interval_end: { type: "float", description: "" },
          existing_default: { type: "float", description: "", default: 5.5 },
          empty_path: { type: "path", description: "", default: "" },
          zero_int: { type: "int", description: "", default: 0 },
        },
      },
    };

    // Positive: server ACK (exclude_none omits default) vs local state (default: null)
    // and vice versa + key order differences must emit zero ops (terminates save loop).
    const equivalent = structuredClone(base);
    equivalent.graph.variables = {
      interval_start: { description: "", type: "float" },
      interval_end: { default: null, type: "float" } as any,
      existing_default: { default: 5.5, description: "", type: "float" },
      empty_path: { type: "path", description: "", default: "" },
      zero_int: { type: "int", description: "", default: 0 },
    };
    expect(diffDocument(base, equivalent)).toEqual([]);
    expect(diffDocument(equivalent, base)).toEqual([]);

    // Negative 1: clearing a real non-null default (5.5 -> null) MUST emit an op.
    const clearedDefault = structuredClone(base);
    clearedDefault.graph.variables!.existing_default = {
      type: "float",
      description: "",
      default: null,
    };
    expect(diffDocument(base, clearedDefault)).toEqual([
      {
        op: "graph.map.set",
        field: "variables",
        key: "existing_default",
        value: { type: "float", description: "", default: null },
        remove: false,
      },
    ]);

    // Negative 2: empty string "" and numeric 0 defaults MUST stay distinct from null.
    const clearedPath = structuredClone(base);
    clearedPath.graph.variables!.empty_path = { type: "path", description: "", default: null };
    expect(diffDocument(base, clearedPath)).toHaveLength(1);

    const clearedZero = structuredClone(base);
    clearedZero.graph.variables!.zero_int = { type: "int", description: "", default: null };
    expect(diffDocument(base, clearedZero)).toHaveLength(1);

    // Negative 3: opaque null extension on VariableDeclaration MUST NOT be masked.
    const withNullExt = structuredClone(base);
    (withNullExt.graph.variables!.interval_end as any).custom_ext = null;
    expect(diffDocument(base, withNullExt)).toHaveLength(1);

    // Negative 4: explicit null on node params & port_values MUST NOT be masked.
    const nullParam = structuredClone(base);
    nullParam.graph.nodes[0].params = { x: null, added_null: null };
    nullParam.graph.nodes[0].port_values = { in_port: null };
    expect(diffDocument(base, nullParam)).toEqual([
      { op: "node.map.set", id: "a", field: "params", key: "x", value: null, remove: false },
      { op: "node.map.set", id: "a", field: "params", key: "added_null", value: null, remove: false },
      { op: "node.map.set", id: "a", field: "port_values", key: "in_port", value: null, remove: false },
    ]);
  });
});
