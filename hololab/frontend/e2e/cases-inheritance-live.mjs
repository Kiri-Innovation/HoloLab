// Launch with scripts/test-cases-live.py --incremental. Runs real jobs on an
// isolated compute node, and inspects attributed job IDs and file bytes.
import { chromium, expect } from "@playwright/test";
import { randomUUID } from "node:crypto";
import { mkdtemp, stat, utimes, writeFile, unlink } from "node:fs/promises";
import { join } from "node:path";

const base = process.env.HOLOLAB_CASES_TEST_URL;
const workspace = process.env.HOLOLAB_CASES_TEST_DATA;
if (!workspace || !/^http:\/\/127\.0\.0\.1:\d+$/.test(base ?? "")) {
  throw new Error("Use the isolated Cases test launcher.");
}
async function api(path, method = "GET", body, status = 200) {
  const response = await fetch(base + path, {
    method,
    ...(body === undefined ? {} : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
  });
  const data = await response.json();
  expect(response.status, JSON.stringify({ path, data })).toBe(status);
  return data;
}

const [node] = await api("/api/nodes");
expect(node.node_name).toBe("hololab-cases-test");
const inputDir = await mkdtemp(join(workspace, "inheritance-data-"));
const aPath = join(inputDir, "a.txt");
const bPath = join(inputDir, "b.txt");
await writeFile(aPath, "alpha");
await writeFile(bPath, "bravo");

function algorithm(id, name, x, y, params = {}, param_bindings = {}) {
  return { id, algorithm_name: `community/cases-live-${name}`, algorithm_version: "0.0.1",
    assigned_node_id: node.node_id, position: { x, y }, params, param_bindings };
}
const graph = {
  variables: { path: { type: "path" }, passes: { type: "int", default: 1 } },
  variable_values: { path: aPath, passes: 2 },
  nodes: [
    algorithm("read", "read", 90, 150, {}, { filename: "path", passes: "passes" }),
    algorithm("left", "check", 430, 80),
    algorithm("right", "check", 430, 340),
  ],
  edges: ["left", "right"].map(target => ({
    id: `edge-${target}`, source: "read", sourceHandle: "result", target, targetHandle: "data",
  })),
};
const { workflows_dir: parent_dir } = await api("/api/workflow-files/config");
const workflow = await api("/api/workflow-files", "POST", { parent_dir, name: "Incremental Case fixture" });
const reference = await api(`/api/resolve?${new URLSearchParams({ ref: `hololab://workflow/${workflow.id}` })}`);
expect(reference.related).toMatchObject({
  workflow: `/api/workflows/${workflow.id}`,
  runs: `/api/workflows/${workflow.id}/runs`,
  run: `/api/workflows/${workflow.id}/run`,
  cases: `/api/workflows/${workflow.id}/cases`,
});
const root = reference.related.workflow;
await save();
const cases = reference.related.cases;
const values = { path: bPath, passes: 7 };
const [alpha] = (await api(cases)).cases;
const alphaId = alpha.case_id;
await api(`${cases}/${alphaId}/values`, "PUT", {
  revision: alpha.revision, values: { path: aPath, passes: 2 },
});
const { case_id: beta } = await api(cases, "POST", { name: "New data", copy_from: alphaId });
await api(`${cases}/${beta}/name`, "PATCH", { name: "Beta" });
const listed = (await api(cases)).cases.find(row => row.case_id === beta);
expect(listed).toMatchObject({ name: "Beta", revision: 0, values: { path: aPath, passes: 2 } });
const put = (id, revision, values, status = 200) => api(`${cases}/${id}/values`, "PUT", { revision, values }, status);
await put(beta, listed.revision, { ...listed.values, ...values });
await put(beta, listed.revision, { ...listed.values, ...values }, 409);

const detail = id => api(`/api/snapshots/${id}`);
const batch = request => api(`${cases}/batches`, "POST", request, 202);
const submit = (mode, version_id, case_ids) => batch({ mode, version_id, case_ids, batch_id: randomUUID() });
async function complete(sent) {
  const path = `${cases}/batches/${sent.batch_id}`;
  const terminal = new Set(["done", "failed", "cancelled", "interrupted"]);
  await expect.poll(async () => (await api(path)).attempts.every(a => terminal.has(a.state)),
    { timeout: 60000, intervals: [200, 500, 1000] }).toBe(true);
  const result = {};
  for (const attempt of (await api(path)).attempts) {
    const snap = attempt.snapshot_id ? await detail(attempt.snapshot_id) : null;
    result[attempt.case_id] = { ...attempt, snap,
      jobs: Object.fromEntries((snap?.jobs ?? []).map(job => [job.graph_node_id, job])),
    };
  }
  return result;
}

async function save() {
  const current = await api(`${root}?canvas=true`);
  await api(`${root}/content`, "PUT", {
    id: workflow.id, formatVersion: 1, name: current.name, expected_mtime: current.mtime,
    base_rev: current.rev, graph,
  });
}
const bytes = async job => {
  const handle = await api(`/api/handles/${job.output_handles.result}`);
  return (await fetch(base + handle.proxy_url)).text();
};
function verifyLineage(next, previous, inherited, ran) {
  expect(next.state, next.error).toBe("done");
  expect(next.inherited_nodes).toBe(inherited.length);
  expect(next.executed_nodes).toBe(ran.length);
  expect(next.provenance).toBe(inherited.length ? (ran.length ? "mixed" : "inherited") : "executed");
  const sources = Object.fromEntries(next.snap.case_evidence.inherited_nodes.map(r => [r.graph_node_id, r]));
  expect(Object.keys(sources).sort()).toEqual([...inherited].sort());
  for (const id of inherited) {
    expect(next.jobs[id].job_id).toBe(previous.jobs[id].job_id);
    expect(sources[id]).toMatchObject({
      job_id: previous.jobs[id].job_id,
      source_version_id: previous.version_id,
      source_snapshot_id: previous.snapshot_id,
    });
  }
  for (const id of ran) expect(next.jobs[id].job_id).not.toBe(previous.jobs[id]?.job_id);
  for (const id of ["left", "right"]) {
    expect(next.jobs[id].input_handles.data).toBe(next.jobs.read.output_handles.result);
  }
}

const browser = await chromium.launch({
  headless: true,
  ...(process.env.HOLOLAB_CASES_TEST_CHROME ? { executablePath: process.env.HOLOLAB_CASES_TEST_CHROME } : {}),
});
const page = await browser.newPage({ viewport: { width: 1560, height: 1000 } });
const jsErrors = [];
page.on("pageerror", error => jsErrors.push(error.message));
try {
  const both = [alphaId, beta];
  const baselineRequest = { mode: "full", version_id: null, case_ids: both, batch_id: randomUUID() };
  const first = await batch(baselineRequest);
  expect(await batch({ ...baselineRequest, case_ids: [beta, ...both] })).toEqual(first);
  const v1 = first.attempts[0].version_id;
  await api(`${cases}/batches`, "POST", { ...baselineRequest, mode: "incremental" }, 409);
  await api(`${cases}/batches`, "POST", {
    mode: "incremental", version_id: v1, case_ids: [beta], batch_id: randomUUID(),
  }, 409);
  const initial = await complete(first);
  for (const cid of both) {
    verifyLineage(initial[cid], { jobs: {} }, [], ["read", "left", "right"]);
    expect(initial[cid].snap.case_id).toBe(cid);
  }
  expect(initial[beta].jobs.read.job_id).not.toBe(initial[alphaId].jobs.read.job_id);

  graph.nodes[2].params.suffix = ":v2";
  await save();
  await page.goto(`${base}/w/${workflow.id}`);
  // Mark via the real node menus, then verify the authoritative graph and reload.
  const graphNode = id => page.locator(`[data-graph-node-id="${id}"]`).first();
  const inputNode = graphNode("read");
  const assertBadgePlacement = async (node, count) => {
    const badges = node.locator(".hl-case-preview-badges");
    await expect(badges.locator("span")).toHaveCount(count);
    const placement = await badges.evaluate(el => {
      const r = el.getBoundingClientRect();
      const card = el.parentElement.getBoundingClientRect();
      const labels = [...el.children].map(child => child.getBoundingClientRect());
      return {
        leftAligned: Math.abs(r.left - card.left) < 1,
        below: r.top > card.bottom,
        sameRow: labels.every(rect => Math.abs(rect.top - labels[0].top) < 1),
        transparentToPointer: getComputedStyle(el).pointerEvents === "none",
      };
    });
    expect(placement).toEqual({ leftAligned: true, below: true, sameRow: true, transparentToPointer: true });
  };
  const height = await inputNode.evaluate(el => el.offsetHeight);
  await inputNode.click({ button: "right" });
  await page.getByRole("menuitemcheckbox", { name: "标记为输入预览" }).click();
  await assertBadgePlacement(inputNode, 1);
  expect(await inputNode.evaluate(el => el.offsetHeight)).toBe(height);
  await inputNode.click({ button: "right" });
  await page.getByRole("menuitemcheckbox", { name: "标记为输出预览" }).click();
  await assertBadgePlacement(inputNode, 2);
  expect(await inputNode.evaluate(el => el.offsetHeight)).toBe(height);
  await inputNode.click();
  await expect(inputNode.locator("xpath=ancestor::*[contains(concat(' ', normalize-space(@class), ' '), ' react-flow__node ')][1]")).toHaveClass(/selected/);
  await page.locator(".react-flow__controls-zoomin").click();
  await assertBadgePlacement(inputNode, 2);
  await page.locator(".react-flow__controls-zoomout").click();
  await graphNode("right").click({ button: "right" });
  await page.getByRole("menuitemcheckbox", { name: "标记为输出预览" }).click();
  await expect.poll(async () => (await api(root)).graph.case_preview_nodes).toEqual({ input: "read", output: "right" });
  await page.reload();
  await expect(graphNode("read").getByText("输入预览", { exact: true })).toBeVisible();
  await expect(graphNode("right").getByText("输出预览", { exact: true })).toBeVisible();
  const selector = page.getByRole("button", { name: "当前 Case" });
  await selector.click();
  await expect(page.getByRole("dialog", { name: "Cases", exact: true }).getByRole("button", { name: "Beta", exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
  const browserRun = () => page.waitForResponse(r => r.url().endsWith("/cases/batches") && r.request().method() === "POST");
  const toolbar = browserRun();
  await page.getByRole("button", { name: "运行流程", exact: true }).click();
  const second = await (await toolbar).json();
  const v2 = second.attempts[0].version_id;
  expect(v2).not.toBe(v1);
  const alphaV2 = (await complete(second))[alphaId];
  verifyLineage(alphaV2, initial[alphaId], ["read", "left"], ["right"]);
  expect(await bytes(alphaV2.jobs.right)).toBe("alpha:2:v2");

  const metadataStarts = [];
  await page.route(`**${cases}/previews/**`, route => {
    const pair = new URL(route.request().url()).searchParams;
    metadataStarts.push([pair.get("case_id"), pair.get("version_id")]);
    return route.continue();
  });
  const slowHandle = await api(`/api/handles/${alphaV2.jobs.right.output_handles.result}`);
  let releaseMedia;
  const stalled = new Promise(resolve => { releaseMedia = resolve; });
  let mediaStarted = false;
  const delayMedia = async route => {
    mediaStarted = true;
    await stalled;
    await route.continue().catch(() => {});
  };
  await page.route(url => url.pathname === slowHandle.proxy_url, delayMedia);
  await page.setViewportSize({ width: 420, height: 500 });
  await page.getByRole("button", { name: "快照 × Cases", exact: true }).click();
  const matrix = page.getByRole("dialog", { name: "快照 × Cases" });
  await expect(matrix.getByRole("columnheader")).toHaveCount(2);
  await expect.poll(() => mediaStarted).toBe(true);
  expect(metadataStarts).toEqual([[alphaId, v2]]);
  metadataStarts.length = 0;
  const crop = await page.addStyleTag({ content: `
    .hl-cases-grid-scroll { height: 1px !important; flex: none !important; overflow-anchor: none; }
  ` });
  await matrix.getByLabel("显示全部版本").check();
  await expect(matrix.getByRole("columnheader")).toHaveCount(3);
  await expect.poll(() => metadataStarts).toEqual([[alphaId, v2], [alphaId, v1], [beta, v1]]);
  const summaries = matrix.locator(".hl-case-preview-metadata");
  await expect(summaries).toHaveCount(6);
  const offscreen = await summaries.last().evaluate(summary => new Promise(resolve => {
    const scroller = summary.closest(".hl-cases-grid-scroll");
    scroller.scrollTop = 0;
    scroller.scrollLeft = 0;
    const observer = new IntersectionObserver(([entry]) => {
      observer.disconnect();
      resolve(!entry.isIntersecting);
    }, { root: scroller });
    observer.observe(summary);
  }));
  expect(offscreen).toBe(true);
  await expect(matrix.getByText("alpha:2:v2", { exact: true })).toHaveCount(0);
  releaseMedia();
  await page.unroute(url => url.pathname === slowHandle.proxy_url, delayMedia);
  await crop.evaluate(el => el.remove());
  await page.setViewportSize({ width: 1560, height: 1000 });
  await expect.poll(() => matrix.evaluate(el => {
    const rect = el.getBoundingClientRect();
    return rect.x === 0 && rect.y === 0 && rect.width === innerWidth && rect.height === innerHeight;
  })).toBe(true);
  const versionCell = (name, column) => matrix.getByRole("row").filter({
    has: page.getByRole("rowheader").filter({ hasText: name }),
  }).getByRole("cell").nth(column);
  const defaultV2 = versionCell(alpha.name, 0);
  const betaV2 = versionCell("Beta", 0);
  const betaV1 = versionCell("Beta", 1);
  await expect(betaV2.getByText("暂无结果")).toHaveCount(2);
  const previews = (sid, cid, vid, node = "read", status = 200) => api(
    `${cases}/previews/${sid}?${new URLSearchParams({ case_id: cid, version_id: vid, input_node: node })}`,
    "GET", undefined, status,
  );
  expect((await previews(alphaV2.snapshot_id, alphaId, v2)).input).toMatchObject({
    job_id: initial[alphaId].jobs.read.job_id,
    source_snapshot_id: initial[alphaId].snapshot_id,
    outputs: { result: initial[alphaId].jobs.read.output_handles.result },
  });
  expect((await previews(alphaV2.snapshot_id, alphaId, v2, "absent")).input).toBeNull();
  await previews(alphaV2.snapshot_id, beta, v2, "read", 404);
  await previews(alphaV2.snapshot_id, alphaId, v1, "read", 404);
  await expect(defaultV2.locator(".hl-case-preview-metadata").first()).toHaveAttribute("title", /result/);
  await expect(defaultV2.getByText("alpha:2", { exact: true })).toBeVisible();
  await expect(defaultV2.locator(`[title$="继承自 ${initial[alphaId].snapshot_id}"]`)).toBeVisible();
  const cellLayout = await defaultV2.evaluate(cell => {
    const header = cell.querySelector(".hl-case-cell-header");
    const content = [...cell.querySelectorAll(".hl-case-cell-viewer")];
    const c = cell.getBoundingClientRect();
    const first = content[0].getBoundingClientRect();
    const last = content.at(-1).getBoundingClientRect();
    return {
      headerCount: cell.querySelectorAll(".hl-case-cell-header").length,
      roleCount: header.querySelectorAll(".hl-case-role-controls").length,
      leftGap: first.left - c.left,
      rightGap: c.right - first.right,
      bottomGap: c.bottom - last.bottom,
      width: first.width,
    };
  });
  expect(cellLayout).toEqual({headerCount: 1, roleCount: 2, leftGap: 0, rightGap: 1, bottomGap: 1, width: 322});
  await expect(betaV1.getByText("bravo:7", { exact: true })).toHaveCount(2);
  await expect(betaV1.getByText("alpha:2", { exact: true })).toHaveCount(0);
  await expect(defaultV2.getByText("alpha:2:v2", { exact: true })).toBeVisible();
  if (process.env.HOLOLAB_CASES_SCREENSHOT) await page.screenshot({ path: process.env.HOLOLAB_CASES_SCREENSHOT });
  await page.keyboard.press("Escape");
  await expect(matrix).toBeHidden();
  await expect(page.getByRole("button", { name: "快照 × Cases", exact: true })).toBeFocused();
  await page.getByRole("button", { name: "快照 × Cases", exact: true }).click();
  await matrix.getByLabel(`选择 ${alpha.name} 批测`).check();
  await matrix.getByLabel("选择 Beta 批测").check();
  await matrix.getByRole("combobox", { name: "批测版本" }).selectOption(v2);
  const matrixRun = browserRun();
  await matrix.getByRole("button", { name: "增量运行所选 Cases" }).click();
  const matrixBatch = await (await matrixRun).json();
  const compared = await complete(matrixBatch);
  expect(await batch({
    mode: "incremental", version_id: v2, case_ids: both, batch_id: matrixBatch.batch_id,
  })).toEqual(matrixBatch);
  verifyLineage(compared[alphaId], alphaV2, ["read", "left", "right"], []);
  const traced = compared[alphaId].snap.case_evidence.inherited_nodes.find(item => item.graph_node_id === "read");
  expect(traced).toMatchObject({
    origin_snapshot_id: initial[alphaId].snapshot_id, origin_version_id: v1,
    source_snapshot_id: alphaV2.snapshot_id, source_version_id: v2,
  });
  expect(traced.witness_sha256).toMatch(/^[0-9a-f]{64}$/);
  verifyLineage(compared[beta], initial[beta], ["read", "left"], ["right"]);
  expect(await bytes(compared[beta].jobs.right)).toBe("bravo:7:v2");
  await expect(matrix.getByRole("button", { name: /整格继承/ })).toBeVisible();
  await expect(matrix.getByRole("button", { name: /部分继承/ })).toBeVisible();
  await matrix.getByRole("button", { name: /整格继承/ }).click();
  await page.getByText("继承来源（3）", { exact: true }).click();
  const lineage = page.locator(".hl-case-lineage");
  await expect(lineage.getByRole("button", { name: `版本 ${v2.slice(0, 8)}` })).toHaveCount(3);
  await expect(lineage.getByText(`作业 ${alphaV2.jobs.read.job_id.slice(0, 8)}`)).toBeVisible();
  await page.getByRole("button", { name: "返回草稿", exact: true }).click();

  // Same path, same size and restored mtime, different bytes.
  const previousTimes = await stat(bPath);
  await writeFile(bPath, "delta");
  await utimes(bPath, previousTimes.atime, previousTimes.mtime);
  const replaced = (await complete(await submit("incremental", v2, [beta])))[beta];
  verifyLineage(replaced, compared[beta], [], ["read", "left", "right"]);
  expect(await bytes(replaced.jobs.right)).toBe("delta:7:v2");

  // A Case revision changes upstream effective parameters. The other Case
  // stays isolated and can still inherit its own original production jobs.
  await put(beta, 1, { path: bPath, passes: 8 });
  const configured = await complete(await submit("incremental", v2, both));
  verifyLineage(configured[beta], replaced, [], ["read", "left", "right"]);
  verifyLineage(configured[alphaId], compared[alphaId], ["read", "left", "right"], []);
  expect(await bytes(configured[beta].jobs.right)).toBe("delta:8:v2");

  await unlink(bPath);
  const missing = (await complete(await submit("incremental", v2, [beta])))[beta];
  expect(missing.state).toBe("failed");
  expect(missing.inherited_nodes).toBe(0);
  expect(missing.snapshot_id).toBeNull();
  await writeFile(bPath, "delta");
  const fixed = (await complete(await submit("incremental", v2, [beta])))[beta];
  verifyLineage(fixed, configured[beta], [], ["read", "left", "right"]);

  await writeFile(bPath, "fixture upstream failure");
  const failedProducer = (await complete(await submit("incremental", v2, [beta])))[beta];
  expect(failedProducer.state).toBe("failed");
  expect(failedProducer.inherited_nodes).toBe(0);
  expect(Object.keys(failedProducer.jobs)).toEqual(["read"]);
  expect(failedProducer.jobs.read.state).toBe("failed");
  await writeFile(bPath, "delta");
  const repaired = (await complete(await submit("incremental", v2, [beta])))[beta];
  verifyLineage(repaired, fixed, [], ["read", "left", "right"]);

  // A newer failed downstream attempt cannot reintroduce an older result.
  graph.nodes[2].params.suffix = "fail";
  await save();
  const broken = (await complete(await submit("incremental", null, [beta])))[beta];
  expect(broken.state).toBe("failed");
  expect(broken.jobs.right.state).toBe("failed");
  expect(broken.jobs.read.job_id).toBe(repaired.jobs.read.job_id);
  const recovered = (await complete(await submit("incremental", v2, [beta])))[beta];
  verifyLineage(recovered, repaired, [], ["read", "left", "right"]);
  const oldOutput = await api(`/api/handles/${recovered.jobs.left.output_handles.result}`);
  expect(oldOutput.absolute_path.startsWith(workspace)).toBe(true);
  await writeFile(oldOutput.absolute_path, "tampered output");
  const repairedOutput = (await complete(await submit("incremental", v2, [beta])))[beta];
  verifyLineage(repairedOutput, recovered, ["read", "right"], ["left"]);
  expect(await bytes(repairedOutput.jobs.left)).toBe("delta:8");


  // Missing external identity (symlink output) and a non-declaring pack
  // result in real fresh jobs while the verified common upstream survives.
  graph.nodes[1].algorithm_name = "community/cases-live-opaque";
  graph.nodes[2].params.suffix = "symlink";
  await save();
  const weak = (await complete(await submit("incremental", null, [beta])))[beta];
  expect(weak.state, weak.error).toBe("done");
  const weakAgain = (await complete(await submit("incremental", weak.version_id, [beta])))[beta];
  verifyLineage(weakAgain, weak, ["read"], ["left", "right"]);

  // Original job attribution protects its artifact even if the producer
  // snapshot is removed. The inherited result continues to address it.
  const removal = await api(`/api/snapshots/${initial[alphaId].snapshot_id}/deletion-preview`);
  expect(removal.artifacts.shared_count).toBeGreaterThanOrEqual(2);
  await api(`/api/snapshots/${initial[alphaId].snapshot_id}`, "DELETE");
  expect(await bytes(configured[alphaId].jobs.read)).toBe("alpha:2");
  expect((await detail(configured[alphaId].snapshot_id)).jobs.map(j => j.job_id)).toContain(initial[alphaId].jobs.read.job_id);

  const forced = (await complete(await submit("full", v2, [alphaId])))[alphaId];
  verifyLineage(forced, configured[alphaId], [], ["read", "left", "right"]);
  expect((await api(`${root}/runs`))).toEqual([]);

  // The file API can replace the markings. A node introduced in this version
  // has no result in earlier versions, even though it has a result now.
  graph.nodes = [algorithm("image", "image", 100, 120)];
  graph.edges = [];
  graph.case_preview_nodes = { output: "image" };
  await save();
  expect((await api(root)).graph.case_preview_nodes).toEqual({ output: "image" });
  const image = (await complete(await submit("full", null, [alphaId])))[alphaId];
  expect(image.state, image.error).toBe("done");
  expect(image.version_id).not.toBe(v2);
  await page.reload();
  await expect(graphNode("image").getByText("输出预览", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "快照 × Cases", exact: true }).click();
  await matrix.getByLabel("显示全部版本").check();
  const rendered = versionCell(alpha.name, 0).locator(".hl-case-cell-viewer img");
  await expect.poll(async () => rendered.count() ? rendered.evaluate(el => el.naturalWidth) : 0).toBeGreaterThan(0);
  await expect(matrix.getByRole("button", { name: "打开输出预览" })).toHaveCount(0);
  const expand = versionCell(alpha.name, 0).getByRole("button", { name: "放大输出预览大小" });
  await expand.click();
  await expect(expand.or(versionCell(alpha.name, 0).getByRole("button", { name: "恢复输出预览大小" }))).toHaveAttribute("aria-expanded", "true");
  await expect(rendered).toBeVisible();
  await versionCell(alpha.name, 0).getByRole("button", { name: "恢复输出预览大小" }).click();

  const priorColumn = await matrix.locator(`th[title="${v2}"]`).evaluate(el => el.cellIndex - 1);
  const earlier = versionCell(alpha.name, priorColumn);
  await earlier.scrollIntoViewIfNeeded();
  await expect(earlier.getByText("该快照没有此节点的已完成结果")).toBeVisible();
  await page.setViewportSize({ width: 390, height: 740 });
  await expect.poll(() => matrix.evaluate(el => el.getBoundingClientRect().width)).toBe(390);
  await matrix.getByRole("button", { name: "关闭" }).click();
  await expect(matrix).toBeHidden();
  expect(jsErrors).toEqual([]);
  console.log("Cases incremental live acceptance passed");
} finally {
  await browser.close();
}
