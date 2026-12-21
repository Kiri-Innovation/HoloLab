import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { createRef } from "react";
import { latestAttemptByCase } from "./Cases";
import { CaseCellPreviews } from "./CaseCellPreviews";

describe("latestAttemptByCase", () => {
  it("picks each Case's own newest attempt without mixing Cases or falling back on failure", () => {
    const attempts = [
      { case_id: "alpha", attempt_id: "a-new", version_id: "v2", snapshot_id: "snap-a2", state: "done" },
      { case_id: "gamma", attempt_id: "g-fail", version_id: "v2", snapshot_id: null, state: "failed" },
      { case_id: "alpha", attempt_id: "a-old", version_id: "v1-star", snapshot_id: "snap-a1", state: "done" },
      { case_id: "beta", attempt_id: "b-star", version_id: "v1-star", snapshot_id: "snap-b1", state: "done" },
      { case_id: "gamma", attempt_id: "g-old", version_id: "v1-star", snapshot_id: "snap-g1", state: "done" },
    ];
    const latest = latestAttemptByCase(attempts);
    expect(latest.get("alpha")?.snapshot_id).toBe("snap-a2");
    expect(latest.get("alpha")?.version_id).toBe("v2");
    expect(latest.get("beta")?.snapshot_id).toBe("snap-b1");
    expect(latest.get("beta")?.version_id).toBe("v1-star");
    // Failed latest attempt with no snapshot must stay null rather than fabricating from snap-g1.
    expect(latest.get("gamma")?.attempt_id).toBe("g-fail");
    expect(latest.get("gamma")?.snapshot_id).toBeNull();
    expect(latest.get("unrun")).toBeUndefined();
  });
});

describe("CaseCellPreviews minimalist empty states", () => {
  it("renders completely blank cell when empty without header or details", () => {
    const html = renderToStaticMarkup(
      <CaseCellPreviews
        workflowId="wf-1"
        caseId="alpha"
        versionId="v1"
        snapshotId={null}
        nodes={{ output: "out-node" }}
        scrollRoot={createRef<HTMLDivElement>()}
        expanded={null}
        onExpand={() => {}}
        header={undefined}
        computeNodesById={{}}
      />,
    );
    expect(html).toBe('<div class="hl-case-cell-previews"></div>');
    expect(html).not.toContain("hl-case-cell-header");
    expect(html).not.toContain("暂无结果");
    expect(html).not.toContain("输入");
    expect(html).not.toContain("输出");
  });

  it("renders only the Case name bar and no verbose placeholder when input has no snapshot", () => {
    const html = renderToStaticMarkup(
      <CaseCellPreviews
        workflowId="wf-1"
        caseId="alpha"
        versionId=""
        snapshotId={null}
        nodes={{ input: "in-node" }}
        scrollRoot={createRef<HTMLDivElement>()}
        expanded={null}
        onExpand={() => {}}
        header={<label className="hl-case-row-name"><span>Alpha Case</span></label>}
        computeNodesById={{}}
      />,
    );
    expect(html).toContain("hl-case-cell-header");
    expect(html).toContain("Alpha Case");
    expect(html).not.toContain('class="hl-case-cell-preview"');
    expect(html).not.toContain("<section");
    expect(html).not.toContain("hl-case-cell-message");
    expect(html).not.toContain("暂无结果");
    expect(html).not.toContain("该快照没有此节点的已完成结果");
    expect(html).not.toContain("等待加载元数据");
    expect(html).not.toContain("输入预览");
  });
});
