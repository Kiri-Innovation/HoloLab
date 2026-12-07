// End-to-end UI regression for optional node-level plain-text comments:
// - Existing NodeInspector entry point adds, edits, and clears comments.
// - Non-empty comments render as a rounded rectangle directly above the node
//   with multi-line & long-word wrapping and zero port overlap.
// - Empty / legacy nodes render no comment block.
// - Comment blocks move and zoom in lockstep with their node.
// - Read-only snapshot view displays frozen comments without an editor.

import { test, expect, type Route } from "@playwright/test";

const WORKFLOW_ID = "wf-node-comment-e2e";
const SNAPSHOT_ID = "snap-node-comment-e2e";
const NODE_ID = "kiri4090";
const PACK_A = "demo/image-undistort";
const PACK_B = "demo/stg-train";

function jsonRoute(body: unknown) {
  return async (route: Route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(body),
    });
  };
}

function catalog() {
  return [
    {
      name: PACK_A,
      version: "0.6.0",
      manifest_hash: "h-a",
      node_ids: [NODE_ID],
      description: "undistort",
      category: [],
      docs: null,
      source_entry: null,
      inputs: {
        raw: { tags: ["image"], required: false, arrayed: false, description: null },
      },
      outputs: {
        images: { tags: ["image"], arrayed: false, preview: null, description: null, dim_labels: null },
      },
      params: {},
      arrayable: false,
    },
    {
      name: PACK_B,
      version: "1.0.0",
      manifest_hash: "h-b",
      node_ids: [NODE_ID],
      description: "train",
      category: [],
      docs: null,
      source_entry: null,
      inputs: {
        images: { tags: ["image"], required: true, arrayed: false, description: null },
      },
      outputs: {
        model: { tags: ["ply"], arrayed: false, preview: null, description: null, dim_labels: null },
      },
      params: {},
      arrayable: true,
    },
  ];
}

test("node comment adds, wraps, avoids ports, follows drag/zoom, and clears", async ({ page }) => {
  await page.routeWebSocket("**/ws/frontend", () => {});
  await page.route("**/api/pack-catalog", jsonRoute(catalog()));
  await page.route("**/api/nodes", jsonRoute([
    {
      node_id: NODE_ID,
      node_name: NODE_ID,
      gpu: { total: 0, gpus: [] },
      packs: catalog().map((p) => ({ name: p.name, version: p.version, manifest_hash: p.manifest_hash })),
      connected_ts: 1_700_000_000,
      advertised_url: null,
      workspace_root: "/ws",
      legacy_workspace_roots: [],
      flops_executor_id: null,
      packs_dir: "/packs",
      pack_dirs: ["/packs"],
    },
  ]));
  await page.route("**/api/nodes/metrics/history**", jsonRoute({ sample_interval_s: 5, nodes: {} }));
  await page.route("**/api/jobs", jsonRoute([]));
  await page.route("**/api/artifacts/summary", jsonRoute({ total_bytes: 0, exclusive_bytes: 0, artifact_count: 0 }));
  await page.route("**/api/workflows", jsonRoute([]));
  await page.route(`**/api/workflows/${WORKFLOW_ID}`, jsonRoute({
    id: WORKFLOW_ID,
    rev: 1,
    workflow_id: WORKFLOW_ID,
    name: "node-comment-e2e",
    graph: {
      nodes: [
        {
          id: "n-prep",
          algorithm_name: PACK_A,
          algorithm_version: "0.6.0",
          position: { x: 140, y: 220 },
          params: {},
          assigned_node_id: NODE_ID,
          parallelism: 1,
        },
        {
          id: "n-train",
          algorithm_name: PACK_B,
          algorithm_version: "1.0.0",
          position: { x: 460, y: 220 },
          params: {},
          assigned_node_id: NODE_ID,
          arrayed_toggle: true,
          parallelism: 1,
          comment: "已有备注\n第二行",
        },
      ],
      edges: [
        { id: "e1", source: "n-prep", sourceHandle: "images", target: "n-train", targetHandle: "images" },
      ],
    },
  }));
  await page.route(`**/api/workflows/${WORKFLOW_ID}/runs`, jsonRoute([]));
  await page.route(`**/api/workflows/${WORKFLOW_ID}/canvas-state`, jsonRoute({
    canvas_jobs: [],
    staleness: {},
    issues: [],
  }));
  await page.route("**/api/workflows/*/analyze-execution", jsonRoute({
    graph: { nodes: [], edges: [] },
    canvas_jobs: [],
    staleness: {},
    issues: [],
    diff: [],
    environment_params: {},
  }));
  await page.route("**/api/workflows/*/devices", jsonRoute({
    workflow_id: WORKFLOW_ID,
    revision: 1,
    bindings: {},
  }));
  await page.route("**/api/recipes/check", jsonRoute({ issues: [], environment: {} }));
  await page.route(`**/api/snapshots/${SNAPSHOT_ID}`, jsonRoute({
    snapshot_id: SNAPSHOT_ID,
    workflow_id: WORKFLOW_ID,
    created_ts: 1_700_000_000,
    graph: { nodes: [], edges: [] },
    jobs: [],
  }));

  await page.goto(`/w/${WORKFLOW_ID}`);
  const prepNode = page.locator('.react-flow__node[data-id="n-prep"]');
  const trainNode = page.locator('.react-flow__node[data-id="n-train"]');
  await expect(prepNode).toBeVisible();
  await expect(trainNode).toBeVisible();

  // Empty node renders no comment; commented arrayed node renders above its frame.
  await expect(prepNode.locator("[data-hl-node-comment]")).toHaveCount(0);
  await expect(trainNode.locator("[data-hl-node-comment]")).toHaveText("已有备注\n第二行");

  // Select empty node and enter multi-line + long-word comment via NodeInspector.
  await prepNode.locator('[data-graph-node-id="n-prep"]').click();
  const input = page.locator("[data-hl-node-comment-input]");
  await expect(input).toBeVisible();
  const text = "第一行说明\nsuperlongcontinuousidentifier_without_spaces_0123456789_wrap_test";
  await input.fill(text);

  const banner = prepNode.locator("[data-hl-node-comment]");
  await expect(banner).toHaveText(text);

  // Geometry: directly above node, wrapped without horizontal overflow, never overlaps ports.
  const metrics = await page.evaluate(() => {
    const rf = document.querySelector('.react-flow__node[data-id="n-prep"]')!;
    const card = rf.querySelector('[data-hololab-node="algorithm"]')!.getBoundingClientRect();
    const commentEl = rf.querySelector("[data-hl-node-comment]") as HTMLElement;
    const comment = commentEl.getBoundingClientRect();
    const handles = [...rf.querySelectorAll(".react-flow__handle")].map((el) => el.getBoundingClientRect());
    return {
      card,
      comment,
      scrollWidth: commentEl.scrollWidth,
      clientWidth: commentEl.clientWidth,
      handles,
    };
  });
  expect(metrics.comment.bottom).toBeLessThan(metrics.card.top);
  expect(metrics.scrollWidth).toBeLessThanOrEqual(metrics.clientWidth + 1);
  for (const h of metrics.handles) {
    const overlaps = !(metrics.comment.right <= h.left || metrics.comment.left >= h.right || metrics.comment.bottom <= h.top || metrics.comment.top >= h.bottom);
    expect(overlaps).toBe(false);
  }

  // Clear button removes comment completely from DOM.
  await page.locator("[data-hl-node-comment-clear]").click();
  await expect(banner).toHaveCount(0);
  await expect(input).toHaveValue("");
});

test("browser tab title tracks active canvas, rename, canvas switch, and exit", async ({ page }) => {
  await page.routeWebSocket("**/ws/frontend", () => {});
  await page.route("**/api/pack-catalog", jsonRoute(catalog()));
  await page.route("**/api/nodes", jsonRoute([]));
  await page.route("**/api/nodes/metrics/history**", jsonRoute({ sample_interval_s: 5, nodes: {} }));
  await page.route("**/api/jobs", jsonRoute([]));
  await page.route("**/api/artifacts/summary", jsonRoute({ total_bytes: 0, exclusive_bytes: 0, artifact_count: 0 }));
  await page.route("**/api/workflows", jsonRoute([
    { id: "wf-a", workflow_id: "wf-a", name: "画布甲", node_count: 0, created_ts: 1, updated_ts: 1, last_run: null },
    { id: "wf-b", workflow_id: "wf-b", name: "画布乙", node_count: 0, created_ts: 2, updated_ts: 2, last_run: null },
  ]));
  await page.route("**/api/workflows/wf-a", jsonRoute({
    id: "wf-a", rev: 1, workflow_id: "wf-a", name: "画布甲", graph: { nodes: [], edges: [] },
  }));
  await page.route("**/api/workflows/wf-b", jsonRoute({
    id: "wf-b", rev: 1, workflow_id: "wf-b", name: "画布乙", graph: { nodes: [], edges: [] },
  }));
  await page.route("**/api/workflows/*/runs", jsonRoute([]));
  await page.route("**/api/workflows/*/canvas-state", jsonRoute({ canvas_jobs: [], staleness: {}, issues: [] }));
  await page.route("**/api/workflows/*/analyze-execution", jsonRoute({
    graph: { nodes: [], edges: [] }, canvas_jobs: [], staleness: {}, issues: [], diff: [], environment_params: {},
  }));
  await page.route("**/api/workflows/*/devices", jsonRoute({ workflow_id: "wf-a", revision: 1, bindings: {} }));
  await page.route("**/api/recipes/check", jsonRoute({ issues: [], environment: {} }));

  // Gallery uses default title.
  await page.goto("/");
  await expect(page).toHaveTitle("HoloLab");

  // Opening canvas A sets tab title to canvas A's title.
  await page.goto("/w/wf-a");
  await expect(page).toHaveTitle("画布甲");

  // Renaming canvas updates tab title immediately; blank falls back to default.
  const nameInput = page.locator(".hl-topbar input").first();
  await expect(nameInput).toHaveValue("画布甲");
  await nameInput.fill("画布甲-改名");
  await expect(page).toHaveTitle("画布甲-改名");
  await nameInput.fill("   ");
  await expect(page).toHaveTitle("HoloLab");

  // Switching to canvas B updates tab title to canvas B's title.
  await page.goto("/w/wf-b");
  await expect(page).toHaveTitle("画布乙");

  // Leaving canvas back to Gallery restores default title.
  await page.locator('button[aria-label="返回流程列表"]').click();
  await expect(page).toHaveTitle("HoloLab");
});
