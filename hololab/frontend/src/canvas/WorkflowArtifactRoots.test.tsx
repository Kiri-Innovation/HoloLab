import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { WorkflowArtifactRoots } from "./WorkflowArtifactRoots";
import type { ComputeNode } from "../wire";

function makeNode(overrides: Partial<ComputeNode> = {}): ComputeNode {
  return {
    node_id: "node-kiri",
    node_name: "Kiri4090",
    gpu: { count: 1, name: "RTX 4090", total_vram_gb: 24 },
    packs: [],
    connected_ts: 1,
    advertised_url: null,
    workspace_root: "/cloud/cloud-ssd2/hololab",
    legacy_workspace_roots: [],
    job_workspace_root: true,
    flops_executor_id: null,
    packs_dir: null,
    ...overrides,
  };
}

describe("WorkflowArtifactRoots", () => {
  it("renders per-node input, bound logical device badge, default placeholder, and reset button", () => {
    const html = renderToStaticMarkup(
      <WorkflowArtifactRoots
        nodes={[makeNode()]}
        bindings={{ default: "node-kiri" }}
        artifactRoots={{
          state: {
            workflow_id: "wf-test",
            revision: 1,
            roots: { "node-kiri": "/cloud/cloud-ssd3/large-cam-array" },
          },
          error: "",
          savingNode: null,
          setRoot: vi.fn(),
        }}
      />,
    );
    expect(html).toContain("产物存储目录");
    expect(html).toContain("Kiri4090");
    expect(html).toContain("default");
    expect(html).toContain('value="/cloud/cloud-ssd3/large-cam-array"');
    expect(html).toContain("恢复默认");
  });

  it("disables editing and shows upgrade hint for legacy nodes without job_workspace_root", () => {
    const html = renderToStaticMarkup(
      <WorkflowArtifactRoots
        nodes={[makeNode({ job_workspace_root: false })]}
        bindings={{ default: "node-kiri" }}
        artifactRoots={{
          state: { workflow_id: "wf-test", revision: 0, roots: {} },
          error: "",
          savingNode: null,
          setRoot: vi.fn(),
        }}
      />,
    );
    expect(html).toContain("此节点版本暂不支持按画布指定目录");
    expect(html).not.toContain("恢复默认");
  });
});
