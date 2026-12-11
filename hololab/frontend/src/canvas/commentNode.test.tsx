import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { Node, NodeProps } from "@xyflow/react";
import { CommentNode, type CommentNodeData } from "./CommentNode";
import { diffGraphs } from "./diffGraphs";
import { computeStaleness } from "./staleness";
import { duplicateNode } from "./nodeDuplicate";
import { analysisSignatures, semanticGraph } from "./analysisInputs";
import { applyOps, diffDocument } from "./workflowPatch";
import { capabilityGraph } from "./EnvironmentChecks";
import { computePreviewNodeOrder } from "./previewLoadOrder";
import {
  algorithmNodeData,
  commentNodeData,
  graphNodeLabel,
  isAlgorithmGraphNode,
  isCommentGraphNode,
  isNonExecutingGraphNode,
} from "./nodeMeta";
import type { GraphNode, WorkflowGraph } from "../wire";

function makeCommentProps(
  data: CommentNodeData,
  selected = false,
): NodeProps {
  return {
    id: "comment-1",
    type: "comment",
    data,
    selected,
    dragging: false,
    draggable: true,
    selectable: true,
    deletable: true,
    isConnectable: false,
    zIndex: 0,
    positionAbsoluteX: 0,
    positionAbsoluteY: 0,
  } as unknown as NodeProps;
}

function baseGraph(extraNodes: GraphNode[] = []): WorkflowGraph {
  return {
    nodes: [
      {
        id: "n1",
        algorithm_name: "demo/pack",
        algorithm_version: "1.0.0",
        position: { x: 100, y: 120 },
        params: { threshold: 0.5 },
        assigned_node_id: "gpu-0",
        arrayed_toggle: false,
        parallelism: 1,
      },
      ...extraNodes,
    ],
    edges: [],
  };
}

function commentGraphNode(
  id: string,
  comment: string | null,
  position = { x: 420, y: 80 },
): GraphNode {
  return {
    id,
    kind: "comment",
    comment,
    position,
  } as unknown as GraphNode;
}

describe("CommentNode minimalist rendering", () => {
  it("renders zero ports, zero run/status ornaments, and plain-text content", () => {
    const html = renderToStaticMarkup(
      <CommentNode
        {...makeCommentProps({
          kind: "comment",
          comment: "对比实验 A\n仅记录参数选择原因",
        })}
      />,
    );
    expect(html).toContain('data-hl-comment-node="comment-1"');
    expect(html).toContain('data-hl-comment-card-text=""');
    expect(html).toContain("对比实验 A\n仅记录参数选择原因");
    expect(html).not.toContain("react-flow__handle");
    expect(html).not.toContain("<button");
    expect(html).not.toContain("data-hl-node-comment=");
  });

  it("escapes HTML and shows distinct empty placeholders for draft vs snapshot readOnly", () => {
    const escaped = renderToStaticMarkup(
      <CommentNode
        {...makeCommentProps({
          kind: "comment",
          comment: "<img src=x onerror=alert(1)>",
        })}
      />,
    );
    expect(escaped).toContain("&lt;img src=x onerror=alert(1)&gt;");
    expect(escaped).not.toContain("<img");

    const draftEmpty = renderToStaticMarkup(
      <CommentNode {...makeCommentProps({ kind: "comment", comment: null })} />,
    );
    expect(draftEmpty).toContain("双击输入注释");

    const readOnlyEmpty = renderToStaticMarkup(
      <CommentNode
        {...makeCommentProps({ kind: "comment", comment: "   ", readOnly: true })}
      />,
    );
    expect(readOnlyEmpty).toContain("（空注释）");
    expect(readOnlyEmpty).not.toContain("双击输入注释");
  });
});

describe("comment card metadata, duplication, patching, and semantic invariance", () => {
  it("classifies comment nodes as non-executing with no algorithm pack data", () => {
    const gn = commentGraphNode("c1", "hello");
    expect(isCommentGraphNode(gn)).toBe(true);
    expect(isNonExecutingGraphNode(gn)).toBe(true);
    expect(isAlgorithmGraphNode(gn)).toBe(false);
    expect(graphNodeLabel(gn)).toBe("comment");

    const data: CommentNodeData = { kind: "comment", comment: "hello" };
    expect(commentNodeData(data)).toBe(true);
    expect(algorithmNodeData(data)).toBeNull();
  });

  it("duplicates a comment card cleanly at offset position preserving its text", () => {
    const source: Node<Record<string, unknown>> = {
      id: "comment-1",
      type: "comment",
      position: { x: 100, y: 200 },
      data: { kind: "comment", comment: "保留这段说明" },
    };
    const copy = duplicateNode(source, "comment-2");
    expect(copy).toEqual({
      id: "comment-2",
      type: "comment",
      position: { x: 124, y: 224 },
      selected: true,
      data: { kind: "comment", comment: "保留这段说明" },
    });
  });

  it("round-trips add, move, edit, and delete via workflowPatch diffDocument/applyOps", () => {
    const doc0 = { name: "demo", graph: baseGraph() };
    const docAdded = {
      name: "demo",
      graph: baseGraph([commentGraphNode("c1", "初版注释", { x: 300, y: 120 })]),
    };
    const addOps = diffDocument(doc0, docAdded);
    expect(addOps).toEqual([
      {
        op: "node.add",
        node: commentGraphNode("c1", "初版注释", { x: 300, y: 120 }),
      },
    ]);
    expect(applyOps(doc0, addOps)).toEqual(docAdded);

    const docEdited = {
      name: "demo",
      graph: baseGraph([commentGraphNode("c1", "更新后注释", { x: 420, y: 260 })]),
    };
    const editOps = diffDocument(docAdded, docEdited);
    expect(editOps).toEqual([
      { op: "node.pos.set", id: "c1", position: { x: 420, y: 260 } },
      { op: "node.set", id: "c1", value: { comment: "更新后注释" } },
    ]);
    expect(applyOps(docAdded, editOps)).toEqual(docEdited);

    const removeOps = diffDocument(docEdited, doc0);
    expect(removeOps).toEqual([{ op: "node.remove", id: "c1" }]);
    expect(applyOps(docEdited, removeOps)).toEqual(doc0);
  });

  it("keeps diffGraphs, staleness, analysisSignatures, capabilityGraph, and previewOrder invariant", () => {
    const snapshot = baseGraph();
    const withComment = baseGraph([commentGraphNode("c1", "实验备注", { x: 300, y: 50 })]);
    const editedComment = baseGraph([
      commentGraphNode("c1", "修改后的备注", { x: 640, y: 240 }),
      commentGraphNode("c2", null, { x: 100, y: 400 }),
    ]);

    expect(diffGraphs(withComment, snapshot)).toEqual([]);
    expect(diffGraphs(editedComment, withComment)).toEqual([]);
    expect(diffGraphs(snapshot, editedComment)).toEqual([]);

    expect(semanticGraph(withComment)).toEqual(semanticGraph(snapshot));
    expect(semanticGraph(editedComment)).toEqual(semanticGraph(snapshot));
    expect(analysisSignatures(editedComment)).toEqual(analysisSignatures(snapshot));

    expect(capabilityGraph(editedComment)).toEqual(capabilityGraph(snapshot));

    const staleness = computeStaleness(
      editedComment,
      snapshot,
      { n1: { state: "done", job_id: "job-1" } },
      [
        {
          job_id: "job-1",
          graph_node_id: "n1",
          algorithm_name: "demo/pack",
          algorithm_version: "1.0.0",
          state: "done",
          params: { threshold: 0.5 },
        } as any,
      ],
    );
    expect(staleness.n1 ?? null).toBeNull();
    expect(staleness.c1).toBeUndefined();

    const order = computePreviewNodeOrder(
      [
        { id: "n1", kind: "algorithm", position: { x: 100, y: 120 } },
        { id: "c1", kind: "comment", position: { x: 640, y: 240 } },
      ],
      [],
    );
    expect(order.orderedNodeIds).toEqual(["n1"]);
  });
});
