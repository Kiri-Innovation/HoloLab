import { test, expect, type Page } from "@playwright/test";

const PACK = {
  name: "demo/step",
  version: "0.1.0",
  category: "demo",
  description: "Demo algorithm step",
  manifest_hash: "demo-hash",
  node_ids: ["compute-1"],
  inputs: {},
  outputs: {},
  params: {},
};

interface MockGraph {
  nodes: Array<{
    id: string;
    algorithm_name: string;
    algorithm_version: string;
    position: { x: number; y: number };
    params: Record<string, unknown>;
    assigned_node_id: string;
    arrayed_toggle: boolean;
  }>;
  edges: unknown[];
  variables?: Record<string, { type: string; default: unknown }>;
}

async function mountMockWorkflow(
  page: Page,
  workflowId: string,
  graph: MockGraph,
  options?: { snapshotId?: string },
) {
  await page.routeWebSocket("**", () => {});
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    let body: unknown = [];
    if (path === "/api/pack-catalog") {
      body = [PACK];
    } else if (path === "/api/nodes") {
      body = [
        {
          node_id: "compute-1",
          node_name: "Kiri4090",
          workspace_root: "/tmp/hololab",
          packs: [PACK],
          gpu: { count: 1, name: "RTX 4090", vram_bytes: 24 * 1024 ** 3 },
          connected_ts: 1,
        },
      ];
    } else if (path === "/api/nodes/metrics/history") {
      body = { sample_interval_s: 3, nodes: {} };
    } else if (path === `/api/workflows/${workflowId}`) {
      body = {
        workflow_id: workflowId,
        name: workflowId,
        graph,
        created_ts: 1,
        updated_ts: 1,
      };
    } else if (path === `/api/workflows/${workflowId}/device-bindings`) {
      body = { workflow_id: workflowId, revision: 1, bindings: { default: "compute-1" } };
    } else if (path === `/api/workflows/${workflowId}/artifact-roots`) {
      body = { workflow_id: workflowId, revision: 1, roots: {} };
    } else if (path === `/api/workflows/${workflowId}/cases`) {
      body = { workflow_id: workflowId, active_case_id: null, cases: [], attempts: [] };
    } else if (path === `/api/workflows/${workflowId}/runs`) {
      body = options?.snapshotId
        ? [
            {
              snapshot_id: options.snapshotId,
              workflow_id: workflowId,
              created_ts: 100,
              node_count: graph.nodes.length,
              job_count: graph.nodes.length,
              state_counts: { done: graph.nodes.length },
              state: "done",
            },
          ]
        : [];
    } else if (options?.snapshotId && path === `/api/snapshots/${options.snapshotId}`) {
      body = {
        snapshot_id: options.snapshotId,
        workflow_id: workflowId,
        graph,
        created_ts: 100,
        jobs: [],
      };
    } else if (path === "/api/capabilities/check") {
      body = { nodes: {} };
    } else if (path.endsWith("/analyze")) {
      body = { graph, environment_params: {}, diagnostics: [] };
    } else if (path === "/api/jobs") {
      body = [];
    }
    await route.fulfill({ json: body });
  });
}

async function readCanvasMetrics(page: Page) {
  return page.evaluate(() => {
    const rf = document.querySelector(".react-flow")!;
    const rfRect = rf.getBoundingClientRect();
    const vp = document.querySelector(".react-flow__viewport")!;
    const tr = getComputedStyle(vp).transform;
    const match = tr.match(/matrix\(([^,]+),[^,]+,[^,]+,[^,]+,([^,]+),([^)]+)\)/);
    const zoom = match ? parseFloat(match[1]) : 1;
    const nodes = Array.from(document.querySelectorAll(".react-flow__node"));
    let outOfView = 0;
    for (const el of nodes) {
      const r = el.getBoundingClientRect();
      if (
        r.left < rfRect.left - 1.5 ||
        r.right > rfRect.right + 1.5 ||
        r.top < rfRect.top - 1.5 ||
        r.bottom > rfRect.bottom + 1.5
      ) {
        outOfView++;
      }
    }
    const zoomOutBtn = document.querySelector<HTMLButtonElement>(".react-flow__controls-zoomout");
    const zoomInBtn = document.querySelector<HTMLButtonElement>(".react-flow__controls-zoomin");
    return {
      nodeCount: nodes.length,
      zoom,
      transform: tr,
      outOfView,
      zoomOutDisabled: Boolean(zoomOutBtn?.disabled),
      zoomInDisabled: Boolean(zoomInBtn?.disabled),
    };
  });
}

test("large canvas fits all nodes, zooms out consistently via fitView/buttons/wheel, and preserves sidebar & snapshot views", async ({ page }) => {
  // 25 nodes spanning 5,600 x 12,000 flow px (mirrors real 124-node vertical workflow bounds)
  // plus 24 workflow variables to verify left-sidebar scroll non-regression.
  const nodes = Array.from({ length: 25 }, (_, i) => ({
    id: `n-${i}`,
    algorithm_name: PACK.name,
    algorithm_version: PACK.version,
    position: {
      x: -750 + (i % 5) * 1400,
      y: -160 + Math.floor(i / 5) * 3000,
    },
    params: {},
    assigned_node_id: "compute-1",
    arrayed_toggle: false,
  }));
  const variables = Object.fromEntries(
    Array.from({ length: 24 }, (_, i) => [`var_${String(i).padStart(2, "0")}`, { type: "string", default: `v${i}` }]),
  );

  await mountMockWorkflow(page, "wf-large", { nodes, edges: [], variables }, { snapshotId: "snap-large-1" });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/w/wf-large");

  await expect(page.locator(".react-flow__node")).toHaveCount(25);
  await page.locator(".react-flow__controls-fitview").click();
  await expect.poll(async () => (await readCanvasMetrics(page)).outOfView).toBe(0);

  const afterFit = await readCanvasMetrics(page);
  expect(afterFit.outOfView).toBe(0);
  // Old hard-coded 0.05 floor would fail here (~0.029 needed).
  expect(afterFit.zoom).toBeLessThan(0.05);
  expect(afterFit.zoom).toBeGreaterThan(0.002);
  // Manual zoom-out headroom remains available immediately after fitView.
  expect(afterFit.zoomOutDisabled).toBe(false);

  // Clicking "-" zooms out further smoothly until hitting the finite dynamic floor.
  await page.locator(".react-flow__controls-zoomout").click();
  await expect.poll(async () => (await readCanvasMetrics(page)).zoom).toBeLessThan(afterFit.zoom);

  // Wheel zoom-out continues smoothly down to the dynamic floor and stops cleanly.
  const rfBox = (await page.locator(".react-flow").boundingBox())!;
  await page.mouse.move(rfBox.x + rfBox.width / 2, rfBox.y + rfBox.height / 2);
  for (let i = 0; i < 8; i++) {
    await page.mouse.wheel(0, 400);
  }
  await expect.poll(async () => (await readCanvasMetrics(page)).zoomOutDisabled).toBe(true);
  const atFloor = await readCanvasMetrics(page);
  expect(atFloor.zoom).toBeLessThan(afterFit.zoom);
  expect(atFloor.zoom).toBeGreaterThan(0.002);
  expect(atFloor.outOfView).toBe(0);

  // Recover smoothly via "+" button and wheel zoom-in.
  await page.locator(".react-flow__controls-zoomin").click();
  await expect.poll(async () => (await readCanvasMetrics(page)).zoom).toBeGreaterThan(atFloor.zoom);
  await page.mouse.wheel(0, -400);
  await expect.poll(async () => (await readCanvasMetrics(page)).zoom).toBeGreaterThan(atFloor.zoom * 1.15);

  // Trackpad mode: plain wheel pans (keeps zoom); left-sidebar scroll still isolates canvas.
  const trackpadBtn = page.locator(".hl-trackpad-navigation");
  await trackpadBtn.click();
  const beforeTrackpadPan = await readCanvasMetrics(page);
  await page.mouse.move(rfBox.x + rfBox.width / 2, rfBox.y + rfBox.height / 2);
  await page.mouse.wheel(0, 120);
  await expect.poll(async () => (await readCanvasMetrics(page)).transform).not.toBe(beforeTrackpadPan.transform);
  const afterTrackpadPan = await readCanvasMetrics(page);
  expect(afterTrackpadPan.zoom).toBeCloseTo(beforeTrackpadPan.zoom, 5);
  await trackpadBtn.click();

  // Left-sidebar vertical scroll does not zoom or move the canvas.
  const scroller = page.locator(".hl-workflow-sidebar");
  const beforeSidebarWheel = await readCanvasMetrics(page);
  const scrollerBox = (await scroller.boundingBox())!;
  await page.mouse.move(scrollerBox.x + scrollerBox.width / 2, scrollerBox.y + scrollerBox.height / 2);
  await page.mouse.wheel(0, 300);
  await expect.poll(() => scroller.evaluate((el) => el.scrollTop)).toBeGreaterThan(0);
  expect((await readCanvasMetrics(page)).transform).toBe(beforeSidebarWheel.transform);

  // Historical SnapshotCanvas also fits all nodes without clamping at 0.5.
  await page.locator(".hl-runs-panel").getByText("snap-lar").first().click();
  await expect(page.locator(".hl-snapshot-banner")).toBeVisible();
  await expect(page.locator(".react-flow__node")).toHaveCount(25);
  await page.locator(".react-flow__controls-fitview").click();
  await expect.poll(async () => (await readCanvasMetrics(page)).outOfView).toBe(0);
  const snapFit = await readCanvasMetrics(page);
  expect(snapFit.zoom).toBeLessThan(0.05);
  expect(snapFit.zoomOutDisabled).toBe(false);
});

test("normal canvas keeps default 0.5 floor and extreme coordinates clamp safely to positive floor and recover", async ({ page }) => {
  // 1. Small normal canvas
  await mountMockWorkflow(page, "wf-small", {
    nodes: [
      { id: "a", algorithm_name: PACK.name, algorithm_version: PACK.version, position: { x: 0, y: 0 }, params: {}, assigned_node_id: "compute-1", arrayed_toggle: false },
      { id: "b", algorithm_name: PACK.name, algorithm_version: PACK.version, position: { x: 320, y: 80 }, params: {}, assigned_node_id: "compute-1", arrayed_toggle: false },
    ],
    edges: [],
  });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/w/wf-small");
  await expect(page.locator(".react-flow__node")).toHaveCount(2);

  const rfBox = (await page.locator(".react-flow").boundingBox())!;
  await page.mouse.move(rfBox.x + rfBox.width / 2, rfBox.y + rfBox.height / 2);
  for (let i = 0; i < 12; i++) {
    await page.mouse.wheel(0, 400);
  }
  await expect.poll(async () => (await readCanvasMetrics(page)).zoomOutDisabled).toBe(true);
  const smallFloor = await readCanvasMetrics(page);
  expect(smallFloor.zoom).toBeCloseTo(0.5, 2);

  // Recover with fitView
  await page.locator(".react-flow__controls-fitview").click();
  await expect.poll(async () => (await readCanvasMetrics(page)).zoom).toBeGreaterThan(0.6);

  // 2. Extreme coordinates canvas — hits robust positive ABSOLUTE_MIN_ZOOM (0.002) and recovers cleanly.
  await page.unroute("**/api/**");
  await mountMockWorkflow(page, "wf-extreme", {
    nodes: [
      { id: "e1", algorithm_name: PACK.name, algorithm_version: PACK.version, position: { x: -500_000, y: -500_000 }, params: {}, assigned_node_id: "compute-1", arrayed_toggle: false },
      { id: "e2", algorithm_name: PACK.name, algorithm_version: PACK.version, position: { x: 500_000, y: 500_000 }, params: {}, assigned_node_id: "compute-1", arrayed_toggle: false },
    ],
    edges: [],
  });
  await page.goto("/w/wf-extreme");
  await expect(page.locator(".react-flow__node")).toHaveCount(2);

  await page.locator(".react-flow__controls-fitview").click();
  await expect.poll(async () => (await readCanvasMetrics(page)).zoom).toBeCloseTo(0.002, 4);
  const extremeMetrics = await readCanvasMetrics(page);
  expect(extremeMetrics.zoom).toBeGreaterThan(0);
  expect(Number.isFinite(extremeMetrics.zoom)).toBe(true);
  expect(extremeMetrics.zoomOutDisabled).toBe(true);

  // Recover cleanly via "+" button
  await page.locator(".react-flow__controls-zoomin").click();
  await expect.poll(async () => (await readCanvasMetrics(page)).zoom).toBeGreaterThan(0.0021);
  expect((await readCanvasMetrics(page)).zoomOutDisabled).toBe(false);
});
