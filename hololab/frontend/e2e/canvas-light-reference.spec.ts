import { test, expect } from "@playwright/test";
import type { FlopsInsertReferenceParams } from "../src/flops";

const workflowId = "11111111-1111-4111-8111-111111111111";
const nodeId = "step-1";

test("canvas node and workflow references reach Flops without resolving", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.addInitScript(() => {
    const references: FlopsInsertReferenceParams[] = [];
    Object.assign(window, {
      testReferences: references,
      flops: {
        version: 1,
        insertReference: async (payload: FlopsInsertReferenceParams) => {
          references.push(payload);
          return { success: true };
        },
      },
    });
  });
  await page.routeWebSocket("**/*", () => {});
  const resolverRequests: string[] = [];
  await page.route("**/api/**", async route => {
    const { pathname } = new URL(route.request().url());
    if (pathname === "/api/resolve") {
      resolverRequests.push(route.request().url());
      return; // Leave accidental resolver requests pending.
    }
    let json: unknown = [];
    if (pathname === "/api/pack-catalog") json = [{
      name: "demo-echo", version: "0.1.0", manifest_hash: "demo", node_ids: [],
      description: "Example step", category: [], inputs: {}, outputs: {}, params: {}, arrayable: false,
    }];
    if (pathname === `/api/workflows/${workflowId}`) json = {
      workflow_id: workflowId, name: "Reference test", created_ts: 1700000000, updated_ts: 1700000000,
      rev: 0, missing: false,
      graph: {
        nodes: [0, 1].map(i => ({
          id: `step-${i}`, algorithm_name: "demo-echo", algorithm_version: "0.1.0",
          position: { x: i * 330, y: i * 130 }, params: {}, assigned_node_id: null,
        })),
        edges: [],
      },
    };
    if (pathname === `/api/workflows/${workflowId}/canvas-state`) json = { canvas_jobs: [], issues: [], staleness: {} };
    if (pathname === `/api/workflows/${workflowId}/device-bindings`) json = { workflow_id: workflowId, revision: 0, bindings: {} };
    if (pathname === "/api/nodes/metrics/history") json = { sample_interval_s: 5, nodes: {} };
    if (pathname === "/api/artifacts/summary") json = { total_bytes: 0, exclusive_bytes: 0, artifact_count: 0 };
    await route.fulfill({ json });
  });
  await page.goto(`/w/${workflowId}`);
  const node = page.locator(`[data-graph-node-id="${nodeId}"]`);
  await node.getByRole("button", { name: "引用到 Flops", exact: true }).click();
  await page.getByRole("button", { name: "引用到 Flops：引用整张流程", exact: true }).click();

  const origin = new URL(page.url()).origin;
  const nodeToken = `hololab://graph-node/${workflowId}/${nodeId}`;
  const workflowToken = `hololab://workflow/${workflowId}`;
  const resolver = (ref: string) => `${origin}/api/resolve?${new URLSearchParams({ ref })}`;
  const locator = (token: string) => ({
    text: `HoloLab locator: ${token}\nFor current data, GET on demand: ${resolver(token)}`,
    mediaType: "text/plain",
  });
  await expect.poll(() => page.evaluate(() =>
    (window as unknown as { testReferences: FlopsInsertReferenceParams[] }).testReferences
  )).toEqual([
    expect.objectContaining({
      provider: "hololab", type: "workflow_node", resource: { uri: resolver(nodeToken) },
      access: { mode: "link_only" }, snapshot: locator(nodeToken),
      display: expect.objectContaining({ subtitle: `${nodeId} · Reference test` }),
    }),
    expect.objectContaining({
      provider: "hololab", type: "workflow", resource: { uri: `${origin}/w/${workflowId}` },
      access: { mode: "link_only" }, snapshot: locator(workflowToken),
      display: expect.objectContaining({ title: "Reference test" }),
    }),
  ]);
  expect(resolverRequests).toEqual([]);
});
