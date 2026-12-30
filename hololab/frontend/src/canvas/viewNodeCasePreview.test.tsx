import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { ViewNode } from "./ViewNode";
import { CanvasContext } from "./CanvasContext";

vi.mock("@xyflow/react", () => ({
  Handle: () => null,
  Position: { Left: "left", Right: "right" },
}));

vi.mock("./CopyRefButton", () => ({
  CopyRefButton: () => null,
}));

function renderViewNode(opts: {
  id?: string;
  casePreviewNodes?: { input?: string; output?: string };
}) {
  const id = opts.id ?? "viewmxwun2pi2";
  const nodeProps = {
    id,
    data: { kind: "view", title: "visualize", target: null },
    selected: false,
  } as unknown as Parameters<typeof ViewNode>[0];
  return renderToStaticMarkup(
    <CanvasContext.Provider
      value={{
        workflow_id: "wf-pi4",
        workflow_name: "pi4-and-colmap4d-upgrade",
        computeNodesById: {},
        hydrating: false,
        viewer_view: null,
        viewer_view_loaded: false,
        viewer_view_managed: false,
        casePreviewNodes: opts.casePreviewNodes,
      }}
    >
      <ViewNode {...nodeProps} />
    </CanvasContext.Provider>,
  );
}

describe("ViewNode Case preview badges", () => {
  it("renders the 输入预览 badge when marked as Case input preview", () => {
    const html = renderViewNode({ casePreviewNodes: { input: "viewmxwun2pi2" } });
    expect(html).toContain('class="hl-case-preview-badges"');
    expect(html).toContain("<span>输入预览</span>");
    expect(html).not.toContain("<span>输出预览</span>");
  });

  it("renders both badges when marked for input and output", () => {
    const html = renderViewNode({
      casePreviewNodes: { input: "viewmxwun2pi2", output: "viewmxwun2pi2" },
    });
    expect(html).toContain("<span>输入预览</span>");
    expect(html).toContain("<span>输出预览</span>");
  });

  it("omits badges when unmarked or omitted in snapshot view", () => {
    expect(renderViewNode({ casePreviewNodes: {} })).not.toContain("hl-case-preview-badges");
    expect(renderViewNode({ casePreviewNodes: undefined })).not.toContain("hl-case-preview-badges");
  });
});
