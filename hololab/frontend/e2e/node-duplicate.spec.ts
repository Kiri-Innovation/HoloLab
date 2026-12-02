import { expect, test, type Page, type WebSocketRoute } from "@playwright/test";
import { applyOps, type WorkflowOp } from "../src/canvas/workflowPatch";
import type { GraphEdge, GraphNode, WorkflowGraph } from "../src/wire";

const id = "11111111-1111-4111-8111-111111111112";
const path = `/w/${id}`;
const workflow = `/api/workflows/${id}`;
const image = { tags: ["image"], storage: "file" };
const images = { ...image, arrayed: true, dim_labels: ["camera"] };
const packs = [
  { name: "demo/source", inputs: {}, outputs: { image, images }, params: {} },
  {
    name: "demo/step", arrayable: true,
    inputs: { primary: { ...image, scalar: true }, secondary: { ...image, scalar: true, required: false }, batch: image },
    outputs: { out: image }, params: { count: { type: "int", default: 1 } },
  },
].map(pack => ({ ...pack, version: "1.0.0", manifest_hash: "fixture", node_ids: [], category: [] }));

function node(id: string, name: string, x: number, y: number, extra: Partial<GraphNode> = {}): GraphNode {
  return {
    id, algorithm_name: `demo/${name}`, algorithm_version: "1.0.0",
    position: { x, y }, params: {}, assigned_node_id: null, ...extra,
  };
}
const initialEdges: GraphEdge[] = [
  { id: "b", source: "up", sourceHandle: "images", target: "step", targetHandle: "batch", annotation: { order: [2, 1] }, extension: null },
  { id: "p", source: "up", sourceHandle: "image", target: "step", targetHandle: "primary" },
  { id: "s", source: "up", sourceHandle: "image", target: "step", targetHandle: "secondary" },
  { id: "out", source: "step", sourceHandle: "out", target: "preview", targetHandle: "in" },
];

function fixture(graph: WorkflowGraph, forceStaleRevision = false) {
  let document = { id, workflow_id: id, name: "Duplicate input fixture", rev: 0, graph };
  const edits: WorkflowOp[][] = [];
  const sockets = new Set<WebSocketRoute>();
  const send = (socket: WebSocketRoute, payload: unknown) =>
    socket.send(JSON.stringify({ kind: "workflow_changed", payload }));
  async function open(page: Page) {
    await page.routeWebSocket("**/*", socket => {
      sockets.add(socket);
      socket.onClose(() => sockets.delete(socket));
      socket.onMessage(raw => {
        const { kind, payload } = JSON.parse(String(raw));
        if (kind !== "workflow_edit") return;
        expect(payload.id).toBe(id);
        if (forceStaleRevision) {
          forceStaleRevision = false;
          document = { ...document, name: "Concurrent rename", rev: document.rev + 1 };
        }
        if (payload.base_rev !== document.rev) {
          send(socket, {
            ...document, rejected: true, error: "base_rev is behind current revision", request_id: payload.request_id,
          });
          return;
        }
        edits.push(payload.ops);
        document = { ...document, ...applyOps(document, payload.ops), rev: document.rev + 1 };
        for (const peer of sockets) {
          send(peer, { ...document, request_id: payload.request_id });
          send(peer, { id, rev: document.rev, saved: true });
        }
      });
    });
    await page.route("**/api/**", async route => {
      const url = new URL(route.request().url());
      let json: unknown = [];
      if (url.pathname === workflow) json = document;
      if (url.pathname === "/api/pack-catalog") json = packs;
      if (url.pathname === `${workflow}/analyze`) json = {
        graph: document.graph, issues: [], canvas_jobs: [], staleness: {}, diff: [],
      };
      if (url.pathname === `${workflow}/device-bindings`) json = { workflow_id: id, revision: 0, bindings: {} };
      if (url.pathname === "/api/nodes/metrics/history") json = { nodes: {} };
      if (url.pathname === "/api/artifacts/summary") json = { total_bytes: 0, exclusive_bytes: 0, artifact_count: 0 };
      await route.fulfill({ json });
    });
    await page.goto(path);
  }
  return { open, graph: () => document.graph, name: () => document.name, edits };
}

test("a stale duplicate edit rebases its node and wires together", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 });
  const draft = fixture({
    nodes: [
      node("up", "source", 50, 100),
      node("step", "step", 365, 100, { arrayed_toggle: true }),
      { id: "preview", kind: "view", view_type: "artifact-preview", title: "Preview", position: { x: 700, y: 100 } } as GraphNode,
    ],
    edges: initialEdges,
  }, true);
  await draft.open(page);
  await expect(page.locator(".react-flow__edge")).toHaveCount(4);
  await duplicate(page, "step");
  await expect.poll(() => draft.graph().edges.length).toBe(7);
  const copy = draft.graph().nodes.at(-1)!;
  expect(draft.graph().edges.slice(4).every(edge => edge.target === copy.id)).toBe(true);
  expect(draft.name()).toBe("Concurrent rename");
  expect(draft.edits).toHaveLength(1);
  expect(draft.edits[0].map(op => op.op)).toEqual(["node.add", "edge.add", "edge.add", "edge.add"]);
});

const canvasNode = (page: Page, id: string) => page.locator(`.react-flow__node[data-id="${id}"]`);
async function duplicate(page: Page, id: string) {
  await canvasNode(page, id).click({ button: "right", position: { x: 10, y: 8 } });
  await page.getByRole("menuitem", { name: "创建副本" }).click();
}

test("right-click copy persists ordered input edges, fan-out and bindings across tabs and refresh", async ({ page, context }) => {
  await page.setViewportSize({ width: 1440, height: 1000 });
  const original = node("step", "step", 365, 100, {
    arrayed_toggle: true, params: { count: 7 }, param_bindings: { count: "count" },
  });
  const originalNodes = [
    node("up", "source", 50, 100), original,
    { id: "preview", kind: "view", view_type: "artifact-preview", title: "Preview", position: { x: 700, y: 100 } } as GraphNode,
  ];
  const draft = fixture({
    nodes: originalNodes, edges: initialEdges, variables: { count: { type: "int", default: 7 } },
  });
  const other = await context.newPage();
  await draft.open(other);
  await expect(canvasNode(other, "step")).toBeVisible();
  await draft.open(page);
  await expect(page.locator(".react-flow__edge")).toHaveCount(4);

  await duplicate(page, "step");
  await duplicate(page, "step");
  await expect.poll(() => draft.graph().nodes.length).toBe(5);
  const copies = draft.graph().nodes.slice(3);
  expect(new Set(copies.map(copy => copy.id)).size).toBe(2);
  for (const copy of copies) {
    expect(copy).toMatchObject({ arrayed_toggle: true, params: { count: 7 }, param_bindings: { count: "count" } });
    const inputs = draft.graph().edges.filter(edge => edge.target === copy.id);
    expect(inputs.map(({ id: _id, ...edge }) => edge)).toEqual(initialEdges.slice(0, 3).map(({ id: _id, ...edge }) => ({ ...edge, target: copy.id })));
    expect(draft.graph().edges.filter(edge => edge.source === copy.id)).toEqual([]);
    await expect(canvasNode(other, copy.id)).toBeVisible();
  }
  expect(draft.graph().nodes.slice(0, 3)).toEqual(originalNodes);
  expect(draft.graph().edges.slice(0, 4)).toEqual(initialEdges);
  expect(new Set(draft.graph().edges.map(edge => edge.id)).size).toBe(10);
  expect(draft.edits.flat().map(op => op.op).sort()).toEqual([
    ...Array(6).fill("edge.add"), "node.add", "node.add",
  ]);
  await page.reload();
  await expect(page.locator(".react-flow__edge")).toHaveCount(10);
  for (const copy of copies) await expect(canvasNode(page, copy.id)).toBeVisible();

  await duplicate(page, "preview");
  await expect.poll(() => draft.graph().edges.length).toBe(11);
  const previewCopy = draft.graph().nodes.at(-1)!;
  expect(previewCopy).toMatchObject({ kind: "view", title: "Preview" });
  expect(draft.graph().edges.at(-1)).toMatchObject({ source: "step", sourceHandle: "out", target: previewCopy.id, targetHandle: "in" });
});

test("a node without inputs duplicates without edges and the blank pane opens its own menu", async ({ page }) => {
  const errors: Error[] = [];
  page.on("pageerror", error => errors.push(error));
  const draft = fixture({ nodes: [node("up", "source", 50, 100)], edges: [] });
  await draft.open(page);
  await duplicate(page, "up");
  await expect.poll(() => draft.graph().nodes.length).toBe(2);
  expect(draft.graph().edges).toEqual([]);
  await page.locator(".react-flow__pane").click({ button: "right", position: { x: 18, y: 18 } });
  await expect(page.getByRole("dialog", { name: "创建节点" })).toBeVisible();
  await expect(page.getByRole("menuitem", { name: "创建副本" })).toHaveCount(0);
  expect(errors).toEqual([]);
});
