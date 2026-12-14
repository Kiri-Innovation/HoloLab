import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { ReactFlowProvider, type Edge, type Node } from "@xyflow/react";
import type { CatalogPack, GraphNode, WorkflowGraph } from "../wire";
import { CanvasContext } from "./CanvasContext";
import { PortalNode } from "./PortalNode";
import {
  PORTAL_ID_PARAM,
  portalFields,
  portalInPresentation,
  portalOutPresentation,
  referencingPortalOutputs,
  renamePortalInCanvasState,
  validatePortalNodeId,
} from "./portals";
import { PortalInspector } from "./PortalInspector";
import { effectiveOutputType } from "./edgeLabels";
import { validateConnection } from "./connectionValidation";
import { computeStaleness } from "./staleness";
import { diffGraphs } from "./diffGraphs";
import { computeUpstreamBlockers } from "./upstreamBlockers";
import { buildTree, computeMatches } from "./packTree";
import { packCertification } from "./packCertification";

const SRC_PACK: CatalogPack = {
  name: "test/img-cam-src",
  version: "0.1.0",
  manifest_hash: "m-src",
  node_ids: ["node-1"],
  category: ["test"],
  description: null,
  docs: null,
  source_entry: null,
  inputs: {},
  outputs: {
    frames: { tags: ["image"], arrayed: true, dim_labels: ["cam"], storage: "dir", description: null, preview: null },
  },
  params: {},
};

const CONS_CAM_PACK: CatalogPack = {
  name: "test/cam-consumer",
  version: "0.1.0",
  manifest_hash: "m-cons",
  node_ids: ["node-1"],
  category: ["test"],
  description: null,
  docs: null,
  source_entry: null,
  inputs: {
    frames: { tags: ["image"], arrayed: true, dim_labels: ["cam"], require_axis_label_match: true, storage: "dir", description: null, required: true },
  },
  outputs: { out: { tags: ["colmap-cams"], storage: "dir", description: null, preview: null } },
  params: {},
};

const CONS_FRAME_PACK: CatalogPack = {
  ...CONS_CAM_PACK,
  name: "test/frame-consumer",
  inputs: {
    frames: { tags: ["image"], arrayed: true, dim_labels: ["frame"], require_axis_label_match: true, storage: "dir", description: null, required: true },
  },
};

const CONS_SCALAR_PACK: CatalogPack = {
  ...CONS_CAM_PACK,
  name: "test/scalar-consumer",
  inputs: {
    img: { tags: ["image"], arrayed: false, storage: "file", description: null, required: true },
  },
};

const CATALOG_MAP = new Map<string, CatalogPack>([
  ["test/img-cam-src@0.1.0", SRC_PACK],
  ["test/cam-consumer@0.1.0", CONS_CAM_PACK],
  ["test/frame-consumer@0.1.0", CONS_FRAME_PACK],
  ["test/scalar-consumer@0.1.0", CONS_SCALAR_PACK],
  ["@builtin/portal-in@1", portalInPresentation()],
  ["@builtin/portal-out@1", portalOutPresentation()],
]);

function makePortalIn(id: string): GraphNode {
  return {
    id,
    ...portalFields("@builtin/portal-in"),
    algorithm_name: "@builtin/portal-in",
    algorithm_version: "1",
    position: { x: 200, y: 0 },
    params: {},
    assigned_node_id: null,
  };
}

function makePortalOut(id: string, portalId: string): GraphNode {
  return {
    id,
    ...portalFields("@builtin/portal-out"),
    algorithm_name: "@builtin/portal-out",
    algorithm_version: "1",
    position: { x: 800, y: 0 },
    params: { [PORTAL_ID_PARAM]: portalId },
    assigned_node_id: null,
  };
}

describe("wire portals (frontend)", () => {
  it("atomically renames portal-in real node ID across edges and multiple outputs and validates conflicts", () => {
    const nodes: Node<Record<string, unknown>>[] = [
      { id: "src", type: "algorithm", position: { x: 0, y: 0 }, data: { pack: SRC_PACK, params: {} } },
      { id: "p_in", type: "algorithm", position: { x: 200, y: 0 }, data: { pack: portalInPresentation(), params: {} } },
      { id: "p_out_1", type: "algorithm", position: { x: 700, y: 0 }, data: { pack: portalOutPresentation(), params: { portal_id: "p_in" } } },
      { id: "p_out_2", type: "algorithm", position: { x: 700, y: 120 }, data: { pack: portalOutPresentation(), params: { portal_id: "p_in" } } },
    ];
    const edges: Edge[] = [
      { id: "e1", source: "src", sourceHandle: "frames", target: "p_in", targetHandle: "in" },
    ];

    // Conflict and invalid IDs rejected
    expect(validatePortalNodeId("src", "p_in", new Set(nodes.map((n) => n.id)))).toContain("已存在");
    expect(validatePortalNodeId("", "p_in", new Set())).toContain("不能为空");
    expect(validatePortalNodeId("bad id", "p_in", new Set())).toContain("空格");
    expect(validatePortalNodeId("bad/id", "p_in", new Set())).toContain("'/'");

    const renamed = renamePortalInCanvasState(nodes, edges, "p_in", "cams_portal");
    expect(renamed.ok).toBe(true);
    if (renamed.ok) {
      expect(renamed.nodes.map((n) => n.id)).toEqual(["src", "cams_portal", "p_out_1", "p_out_2"]);
      expect(renamed.edges[0].target).toBe("cams_portal");
      expect((renamed.nodes[2].data.params as Record<string, unknown>).portal_id).toBe("cams_portal");
      expect((renamed.nodes[3].data.params as Record<string, unknown>).portal_id).toBe("cams_portal");
    }
  });

  it("detects referencing outputs to prevent silent cascade deletion of portal-in", () => {
    const nodes: Node<Record<string, unknown>>[] = [
      { id: "p_in", type: "algorithm", position: { x: 0, y: 0 }, data: { pack: portalInPresentation(), params: {} } },
      { id: "p_out_1", type: "algorithm", position: { x: 400, y: 0 }, data: { pack: portalOutPresentation(), params: { portal_id: "p_in" } } },
      { id: "p_out_2", type: "algorithm", position: { x: 400, y: 100 }, data: { pack: portalOutPresentation(), params: { portal_id: "p_in" } } },
    ];

    expect(referencingPortalOutputs(nodes, "p_in").map((n) => n.id)).toEqual(["p_out_1", "p_out_2"]);
    // Deleting one output does not touch the other
    expect(referencingPortalOutputs(nodes, "p_in", new Set(["p_out_1"])).map((n) => n.id)).toEqual(["p_out_2"]);
    // Deleting portal-in together with all referencing outputs leaves none blocked
    expect(referencingPortalOutputs(nodes, "p_in", new Set(["p_in", "p_out_1", "p_out_2"]))).toEqual([]);
  });

  it("preserves effective type/array/axis through portals and rejects mismatches and cycles", () => {
    const nodes: GraphNode[] = [
      { id: "src", algorithm_name: "test/img-cam-src", algorithm_version: "0.1.0", position: { x: 0, y: 0 }, params: {}, assigned_node_id: "node-1" },
      makePortalIn("p_in"),
      makePortalOut("p_out", "p_in"),
      { id: "cons_cam", algorithm_name: "test/cam-consumer", algorithm_version: "0.1.0", position: { x: 1000, y: 0 }, params: {}, assigned_node_id: "node-1" },
      { id: "cons_frame", algorithm_name: "test/frame-consumer", algorithm_version: "0.1.0", position: { x: 1000, y: 100 }, params: {}, assigned_node_id: "node-1" },
      { id: "cons_scalar", algorithm_name: "test/scalar-consumer", algorithm_version: "0.1.0", position: { x: 1000, y: 200 }, params: {}, assigned_node_id: "node-1" },
    ];
    const edges = [{ id: "e1", source: "src", sourceHandle: "frames", target: "p_in", targetHandle: "in" }];
    const ctx = { nodes, edges, catalogByKey: CATALOG_MAP };

    expect(effectiveOutputType("p_out", "out", ctx)).toEqual({
      tags: ["image"],
      arrayed: true,
      dimLabels: ["cam"],
    });

    // Matching type/axis accepted
    expect(validateConnection({ source: "p_out", sourceHandle: "out", target: "cons_cam", targetHandle: "frames" }, ctx).ok).toBe(true);
    // Axis mismatch rejected
    expect(validateConnection({ source: "p_out", sourceHandle: "out", target: "cons_frame", targetHandle: "frames" }, ctx).ok).toBe(false);
    // Cardinality mismatch rejected
    expect(validateConnection({ source: "p_out", sourceHandle: "out", target: "cons_scalar", targetHandle: "img" }, ctx).ok).toBe(false);
    // portal-in cannot be source, portal-out cannot be target
    expect(validateConnection({ source: "p_in", sourceHandle: "in", target: "cons_cam", targetHandle: "frames" }, ctx).ok).toBe(false);
    expect(validateConnection({ source: "src", sourceHandle: "frames", target: "p_out", targetHandle: "out" }, ctx).ok).toBe(false);

    // Cycle detection across portals: cons_cam -> p_in_loop ~> p_out_loop -> cons_cam
    const loopCtx = {
      nodes: [
        nodes[3],
        makePortalIn("p_loop"),
        makePortalOut("p_loop_out", "p_loop"),
      ],
      edges: [{ id: "e_to_loop", source: "cons_cam", sourceHandle: "out", target: "p_loop", targetHandle: "in" }],
      catalogByKey: CATALOG_MAP,
    };
    const loopVerdict = validateConnection(
      { source: "p_loop_out", sourceHandle: "out", target: "cons_cam", targetHandle: "frames" },
      loopCtx,
    );
    expect(loopVerdict.ok).toBe(false);
    expect(loopVerdict.reason).toContain("循环");
  });

  it("keeps staleness and diffGraphs clean on equivalent portal rewiring and ID rename, and marks dirty on real source change", () => {
    const srcA: GraphNode = { id: "src_a", algorithm_name: "test/img-cam-src", algorithm_version: "0.1.0", position: { x: 0, y: 0 }, params: {}, assigned_node_id: "node-1" };
    const srcB: GraphNode = { id: "src_b", algorithm_name: "test/img-cam-src", algorithm_version: "0.1.0", position: { x: 0, y: 120 }, params: {}, assigned_node_id: "node-1" };
    const cons: GraphNode = { id: "cons", algorithm_name: "test/cam-consumer", algorithm_version: "0.1.0", position: { x: 900, y: 0 }, params: {}, assigned_node_id: "node-1" };

    const direct: WorkflowGraph = {
      nodes: [srcA, srcB, cons],
      edges: [{ id: "e_direct", source: "src_a", sourceHandle: "frames", target: "cons", targetHandle: "frames" }],
    };
    const viaPortal: WorkflowGraph = {
      nodes: [srcA, srcB, makePortalIn("p1"), makePortalOut("pout1", "p1"), cons],
      edges: [
        { id: "e_in", source: "src_a", sourceHandle: "frames", target: "p1", targetHandle: "in" },
        { id: "e_out", source: "pout1", sourceHandle: "out", target: "cons", targetHandle: "frames" },
      ],
    };
    const renamedPortal: WorkflowGraph = {
      nodes: [srcA, srcB, makePortalIn("cams_main"), makePortalOut("pout1", "cams_main"), cons],
      edges: [
        { id: "e_in", source: "src_a", sourceHandle: "frames", target: "cams_main", targetHandle: "in" },
        { id: "e_out", source: "pout1", sourceHandle: "out", target: "cons", targetHandle: "frames" },
      ],
    };
    const switchedSource: WorkflowGraph = {
      nodes: [srcA, srcB, makePortalIn("cams_main"), makePortalOut("pout1", "cams_main"), cons],
      edges: [
        { id: "e_in", source: "src_b", sourceHandle: "frames", target: "cams_main", targetHandle: "in" },
        { id: "e_out", source: "pout1", sourceHandle: "out", target: "cons", targetHandle: "frames" },
      ],
    };

    const runtimes = {
      src_a: { state: "done", job_id: "j1" },
      src_b: { state: "done", job_id: "j2" },
      cons: { state: "done", job_id: "j3" },
    };

    expect(diffGraphs(viaPortal, direct)).toEqual([]);
    expect(diffGraphs(renamedPortal, viaPortal)).toEqual([]);
    expect(computeStaleness(viaPortal, direct, runtimes).cons).toBeNull();
    expect(computeStaleness(renamedPortal, viaPortal, runtimes).cons).toBeNull();

    // Switching actual source MUST produce diff and self_dirty!
    expect(diffGraphs(switchedSource, renamedPortal).length).toBeGreaterThan(0);
    expect(computeStaleness(switchedSource, renamedPortal, runtimes).cons?.kind).toBe("self_dirty");
  });

  it("resolves upstream blockers through portals, integrates with packTree search, and renders PortalInspector", () => {
    const nodes: Node<Record<string, unknown>>[] = [
      { id: "src", type: "algorithm", position: { x: 0, y: 0 }, data: { pack: SRC_PACK, params: {} } },
      { id: "p_in", type: "algorithm", position: { x: 200, y: 0 }, data: { pack: portalInPresentation(), params: {} } },
      { id: "p_out", type: "algorithm", position: { x: 700, y: 0 }, data: { pack: portalOutPresentation(), params: { portal_id: "p_in" } } },
      { id: "cons", type: "algorithm", position: { x: 950, y: 0 }, data: { pack: CONS_CAM_PACK, params: {} } },
    ];
    const edges: Edge[] = [
      { id: "e1", source: "src", sourceHandle: "frames", target: "p_in", targetHandle: "in" },
      { id: "e2", source: "p_out", sourceHandle: "out", target: "cons", targetHandle: "frames" },
    ];

    const blockersMissing = computeUpstreamBlockers({
      nodes,
      edges,
      runtimeByGraphNode: {},
      canvasJobs: [],
      routing: null,
    });
    expect(blockersMissing.cons).toContain("test/img-cam-src");
    expect(blockersMissing.p_in).toBeUndefined();
    expect(blockersMissing.p_out).toBeUndefined();

    const blockersDone = computeUpstreamBlockers({
      nodes,
      edges,
      runtimeByGraphNode: { src: { state: "done", job_id: "j-src" } },
      canvasJobs: [{ job_id: "j-src", graph_node_id: "src", state: "done", output_handles: { frames: "h-1" } } as any],
      routing: null,
    });
    expect(blockersDone.cons).toBeUndefined();

    // Palette tree search & certification
    expect(packCertification(portalInPresentation())).toBe("builtin");
    expect(packCertification(portalOutPresentation())).toBe("builtin");
    const tree = buildTree([portalInPresentation(), portalOutPresentation()]);
    expect(computeMatches(tree, "传送门").matched.size).toBe(2);

    // PortalInspector renders rename input & linked output list
    const html = renderToStaticMarkup(
      <PortalInspector
        node={nodes[1]}
        nodes={nodes}
        edges={edges}
        edgeTypeCtx={{
          nodes: [
            { id: "src", algorithm_name: "test/img-cam-src", algorithm_version: "0.1.0", position: { x: 0, y: 0 }, params: {}, assigned_node_id: null },
            makePortalIn("p_in"),
            makePortalOut("p_out", "p_in"),
          ],
          edges: [{ id: "e1", source: "src", sourceHandle: "frames", target: "p_in", targetHandle: "in" }],
          catalogByKey: CATALOG_MAP,
        }}
        onRenamePortalIn={() => ({ ok: true })}
        onCreatePortalOutput={() => {}}
        onDeletePortalOutput={() => {}}
        onFocusNode={() => {}}
      />,
    );
    expect(html).toContain("data-hl-inspector-portal-id-input");
    expect(html).toContain("p_out");
    expect(html).toContain("+ 创建出口");
  });

  it("renders portal-in and portal-out as single-line cards without an output list on portal-in", () => {
    const nodes: Node<Record<string, unknown>>[] = [
      { id: "src", type: "algorithm", position: { x: 0, y: 0 }, data: { pack: SRC_PACK, params: {} } },
      { id: "preview_cam", type: "algorithm", position: { x: 200, y: 0 }, data: { pack: portalInPresentation(), params: {} } },
      { id: "portal_out_1", type: "algorithm", position: { x: 700, y: 0 }, data: { pack: portalOutPresentation(), params: { portal_id: "preview_cam" } } },
      { id: "portal_out_2", type: "algorithm", position: { x: 700, y: 100 }, data: { pack: portalOutPresentation(), params: { portal_id: "preview_cam" } } },
      { id: "portal_out_bad", type: "algorithm", position: { x: 700, y: 200 }, data: { pack: portalOutPresentation(), params: { portal_id: "missing_in" } } },
    ];
    const edges: Edge[] = [
      { id: "e1", source: "src", sourceHandle: "frames", target: "preview_cam", targetHandle: "in" },
    ];
    const ctxValue = {
      onParamsChange: () => {},
      onRenamePortalIn: () => ({ ok: true }),
      onCreatePortalOutput: () => {},
      onFocusNode: () => {},
    } as any;

    const makeProps = (node: Node<Record<string, unknown>>) => ({
      id: node.id,
      type: "algorithm",
      data: node.data,
      selected: false,
      isConnectable: true,
      positionAbsoluteX: node.position.x,
      positionAbsoluteY: node.position.y,
      dragging: false,
      zIndex: 0,
    }) as any;

    const inHtml = renderToStaticMarkup(
      <ReactFlowProvider initialNodes={nodes} initialEdges={edges}>
        <CanvasContext.Provider value={ctxValue}>
          <PortalNode {...makeProps(nodes[1])} />
        </CanvasContext.Provider>
      </ReactFlowProvider>,
    );
    expect(inHtml).toContain('data-hl-intrinsic="portal-in"');
    expect(inHtml).toContain("data-hl-portal-row");
    expect(inHtml).toContain("data-hl-portal-id-display");
    expect(inHtml).toContain("data-hl-portal-create-output");
    expect(inHtml).toContain("preview_cam");
    // Must NOT show linked output list or output count on the portal-in card itself
    expect(inHtml).not.toContain("data-hl-portal-jump-output");
    expect(inHtml).not.toContain("data-hl-portal-output-count");
    expect(inHtml).not.toContain("portal_out_1");
    expect(inHtml).not.toContain("portal_out_2");

    const outHtml = renderToStaticMarkup(
      <ReactFlowProvider initialNodes={nodes} initialEdges={edges}>
        <CanvasContext.Provider value={ctxValue}>
          <PortalNode {...makeProps(nodes[2])} />
        </CanvasContext.Provider>
      </ReactFlowProvider>,
    );
    expect(outHtml).toContain('data-hl-intrinsic="portal-out"');
    expect(outHtml).toContain("data-hl-portal-row");
    expect(outHtml).toContain("data-hl-portal-select");
    expect(outHtml).toContain("data-hl-portal-locate-in");
    expect(outHtml).toContain('data-hl-portal-valid="true"');
    expect(outHtml).not.toContain("data-hl-portal-error");

    const badOutHtml = renderToStaticMarkup(
      <ReactFlowProvider initialNodes={nodes} initialEdges={edges}>
        <CanvasContext.Provider value={ctxValue}>
          <PortalNode {...makeProps(nodes[4])} />
        </CanvasContext.Provider>
      </ReactFlowProvider>,
    );
    expect(badOutHtml).toContain('data-hl-portal-valid="false"');
    expect(badOutHtml).toContain("data-hl-portal-error");
    expect(badOutHtml).toContain("missing_in");
  });
});
