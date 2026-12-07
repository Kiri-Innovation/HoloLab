import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { Node } from "@xyflow/react";
import { NodeCommentBanner, NodeCommentField, normalizeNodeComment } from "./NodeCommentBanner";
import { diffGraphs } from "./diffGraphs";
import { computeStaleness } from "./staleness";
import { duplicateNode } from "./nodeDuplicate";
import type { WorkflowGraph } from "../wire";

function makeGraph(comment?: string | null): WorkflowGraph {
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
        ...(comment !== undefined ? { comment } : {}),
      },
    ],
    edges: [],
  };
}

describe("node comment helpers and renderer", () => {
  it("normalizes missing, empty, and whitespace-only comments to null", () => {
    expect(normalizeNodeComment(undefined)).toBeNull();
    expect(normalizeNodeComment(null)).toBeNull();
    expect(normalizeNodeComment("")).toBeNull();
    expect(normalizeNodeComment("   \n\t  ")).toBeNull();
    expect(normalizeNodeComment("第一行\n第二行")).toBe("第一行\n第二行");
  });

  it("does not render DOM when comment is empty or whitespace-only", () => {
    expect(renderToStaticMarkup(<NodeCommentBanner comment={undefined} />)).toBe("");
    expect(renderToStaticMarkup(<NodeCommentBanner comment={null} />)).toBe("");
    expect(renderToStaticMarkup(<NodeCommentBanner comment="" />)).toBe("");
    expect(renderToStaticMarkup(<NodeCommentBanner comment={"   \n "} />)).toBe("");
  });

  it("renders non-empty plain-text comment above the node with HTML escaped", () => {
    const html = renderToStaticMarkup(
      <NodeCommentBanner comment={"第一行说明\n<script>alert(1)</script>"} />,
    );
    expect(html).toContain('data-hl-node-comment=""');
    expect(html).toContain("第一行说明\n&lt;script&gt;alert(1)&lt;/script&gt;");
    expect(html).not.toContain("<script>");
  });

  it("renders inspector textarea and shows clear button only when non-empty", () => {
    const emptyHtml = renderToStaticMarkup(<NodeCommentField value="" onChange={() => {}} />);
    expect(emptyHtml).toContain('data-hl-node-comment-input=""');
    expect(emptyHtml).not.toContain('data-hl-node-comment-clear=""');

    const filledHtml = renderToStaticMarkup(<NodeCommentField value="备注内容" onChange={() => {}} />);
    expect(filledHtml).toContain('data-hl-node-comment-input=""');
    expect(filledHtml).toContain('data-hl-node-comment-clear=""');
    expect(filledHtml).toContain("备注内容");
  });
});

describe("comment edits are strictly non-structural", () => {
  it("produces no structural diff in diffGraphs when only comment changes", () => {
    const snapshot = makeGraph(undefined);
    const added = makeGraph("新增多行\n备注");
    const edited = makeGraph("修改后的备注");
    const cleared = makeGraph(null);

    expect(diffGraphs(added, snapshot)).toEqual([]);
    expect(diffGraphs(edited, added)).toEqual([]);
    expect(diffGraphs(cleared, added)).toEqual([]);
  });

  it("keeps completed node fresh (non-stale) in computeStaleness when comment changes", () => {
    const snapshot = makeGraph("旧备注");
    const draft = makeGraph("新备注\n不影响历史结果");
    const staleness = computeStaleness(
      draft,
      snapshot,
      { n1: { state: "done", job_id: "job-1" } },
      [{ job_id: "job-1", graph_node_id: "n1", algorithm_name: "demo/pack", algorithm_version: "1.0.0", state: "done", params: { threshold: 0.5 } } as any],
    );
    expect(staleness.n1 ?? null).toBeNull();
  });

  it("preserves comment when duplicating algorithm and view nodes", () => {
    const algoNode: Node<Record<string, unknown>> = {
      id: "n1",
      type: "algorithm",
      position: { x: 10, y: 20 },
      data: {
        pack: { name: "demo/pack", version: "1.0.0", inputs: {}, outputs: {}, params: {} },
        assigned_node_id: null,
        params: {},
        comment: "算法节点备注",
      },
    };
    const algoCopy = duplicateNode(algoNode, "n2");
    expect(algoCopy.data.comment).toBe("算法节点备注");

    const viewNode: Node<Record<string, unknown>> = {
      id: "v1",
      type: "view",
      position: { x: 40, y: 50 },
      data: { kind: "view", title: "visualize", comment: "视图节点备注" },
    };
    const viewCopy = duplicateNode(viewNode, "v2");
    expect(viewCopy.data.comment).toBe("视图节点备注");
  });
});
