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
const workflow = await api("/api/workflows", "POST", { name: "Incremental Case fixture", graph });
const root = `/api/workflows/${workflow.workflow_id}`;
const cases = `${root}/cases`;
const beta = (await api(cases, "POST", { name: "Beta" })).case_id;
const put = (id, revision, values) => api(`${cases}/${id}/values`, "PUT", { revision, values });
await put(beta, 0, { path: bPath, passes: 7 });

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
  const current = await api(root);
  await api("/api/workflows", "POST", {
    workflow_id: workflow.workflow_id, name: current.name, base_updated_ts: current.updated_ts, graph,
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
  const both = ["default", beta];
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
  expect(initial[beta].jobs.read.job_id).not.toBe(initial.default.jobs.read.job_id);

  graph.nodes[2].params.suffix = ":v2";
  await save();
  await page.goto(`${base}/w/${workflow.workflow_id}`);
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
  const alphaV2 = (await complete(second)).default;
  verifyLineage(alphaV2, initial.default, ["read", "left"], ["right"]);
  expect(await bytes(alphaV2.jobs.right)).toBe("alpha:2:v2");

  await page.getByRole("button", { name: "快照 × Cases", exact: true }).click();
  const matrix = page.getByRole("region", { name: "快照 × Cases" });
  await matrix.getByLabel("显示全部版本").check();
  await expect(matrix.getByRole("columnheader")).toHaveCount(3);
  await matrix.getByLabel("选择 Default 批测").check();
  await matrix.getByLabel("选择 Beta 批测").check();
  await matrix.getByRole("combobox", { name: "批测版本" }).selectOption(v2);
  const matrixRun = browserRun();
  await matrix.getByRole("button", { name: "增量运行所选 Cases" }).click();
  const matrixBatch = await (await matrixRun).json();
  const compared = await complete(matrixBatch);
  expect(await batch({
    mode: "incremental", version_id: v2, case_ids: both, batch_id: matrixBatch.batch_id,
  })).toEqual(matrixBatch);
  verifyLineage(compared.default, alphaV2, ["read", "left", "right"], []);
  const traced = compared.default.snap.case_evidence.inherited_nodes.find(item => item.graph_node_id === "read");
  expect(traced).toMatchObject({
    origin_snapshot_id: initial.default.snapshot_id, origin_version_id: v1,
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
  verifyLineage(configured.default, compared.default, ["read", "left", "right"], []);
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
  const removal = await api(`/api/snapshots/${initial.default.snapshot_id}/deletion-preview`);
  expect(removal.artifacts.shared_count).toBeGreaterThanOrEqual(2);
  await api(`/api/snapshots/${initial.default.snapshot_id}`, "DELETE");
  expect(await bytes(configured.default.jobs.read)).toBe("alpha:2");
  expect((await detail(configured.default.snapshot_id)).jobs.map(j => j.job_id)).toContain(initial.default.jobs.read.job_id);

  const forced = (await complete(await submit("full", v2, ["default"]))).default;
  verifyLineage(forced, configured.default, [], ["read", "left", "right"]);
  expect((await api(`${root}/runs`))).toEqual([]);
  expect(jsErrors).toEqual([]);
  console.log("Cases incremental live acceptance passed");
} finally {
  await browser.close();
}
