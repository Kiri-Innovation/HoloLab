// Run against an isolated HoloLab gateway + compute node with the fixture
// packs below. The script refuses a gateway without its fixture node.
import { chromium, expect } from "@playwright/test";
import { mkdtemp, readFile, writeFile } from "node:fs/promises";
import { randomUUID } from "node:crypto";
import { join } from "node:path";

const base = process.env.HOLOLAB_CASES_TEST_URL;
const workspace = process.env.HOLOLAB_CASES_TEST_DATA;
if (!base || !workspace || !/^http:\/\/127\.0\.0\.1:\d+$/.test(base)) {
  throw new Error("Set HOLOLAB_CASES_TEST_URL and HOLOLAB_CASES_TEST_DATA for the isolated fixture.");
}
async function api(path, method = "GET", body, expectedStatus = 200) {
  const response = await fetch(base + path, {
    method,
    ...(body === undefined ? {} : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
  });
  const data = await response.json();
  expect(response.status, JSON.stringify({ path, data })).toBe(expectedStatus);
  return data;
}

const [node] = await api("/api/nodes");
expect(node.node_name).toBe("hololab-cases-test");
const inputs = await mkdtemp(join(workspace, "inputs-"));
const firstPath = join(inputs, "first.txt");
const secondPath = join(inputs, "second.txt");
await writeFile(firstPath, "first");
await writeFile(secondPath, "second");
const graph = {
  variables: {
    calibration: { type: "path" },
    passes: { type: "int", default: 1 },
  },
  variable_values: { calibration: firstPath, passes: 2 },
  nodes: [
    { id: "read", algorithm_name: "community/cases-live-read", algorithm_version: "0.0.1",
      assigned_node_id: node.node_id, position: { x: 90, y: 160 }, label: "Read calibration",
      params: {}, param_bindings: { filename: "calibration", passes: "passes" } },
    { id: "check", algorithm_name: "community/cases-live-check", algorithm_version: "0.0.1",
      assigned_node_id: node.node_id, position: { x: 450, y: 160 }, label: "Check output", params: {} },
  ],
  edges: [{ id: "wire", source: "read", sourceHandle: "result", target: "check", targetHandle: "data" }],
};
const flow = await api("/api/workflows", "POST", { name: "Case isolation fixture", graph });
const root = `/api/workflows/${flow.workflow_id}`;
const cases = `${root}/cases`;
const ordinary = await api(`${root}/run`, "POST", {});
const detail = sid => api(`/api/snapshots/${sid}`);
const waitDone = sid => api(`/api/snapshots/${sid}?wait_for_state=done&timeout=20`);
const original = await waitDone(ordinary.snapshot_id);
expect(original.jobs.map(job => job.state)).toEqual(["done", "done"]);
await api(`${root}/runs/${ordinary.snapshot_id}`, "PATCH", { favorite: true });
const originalFile = (await api(root)).path;
const originalBytes = originalFile ? await readFile(originalFile) : null;

const browser = await chromium.launch({
  headless: true,
  ...(process.env.HOLOLAB_CASES_TEST_CHROME ? { executablePath: process.env.HOLOLAB_CASES_TEST_CHROME } : {}),
});
const page = await browser.newPage({ viewport: { width: 1550, height: 1000 } });
const errors = [];
page.on("pageerror", error => errors.push(error.message));
try {
  await page.goto(`${base}/w/${flow.workflow_id}`);
  const selector = page.getByRole("combobox", { name: "当前 Case" });
  await expect(selector).toHaveValue("default");
  await page.getByRole("tab", { name: "Workflow", exact: true }).click();
  const variables = page.locator("details.hl-workflow-variables");
  const variableSummary = variables.getByText("工作流变量（2）", { exact: true });
  await expect(variables).toHaveJSProperty("open", true);
  await variableSummary.click();
  await expect(variables).toHaveJSProperty("open", false);
  await expect.poll(() => page.evaluate(() => localStorage.getItem("hololab.canvas.workflowVariablesOpen"))).toBe("false");
  await page.reload();
  await expect(selector).toHaveValue("default");
  const workflowTab = page.getByRole("tab", { name: "Workflow", exact: true });
  if (await workflowTab.getAttribute("aria-selected") !== "true") await workflowTab.click();
  await expect(variables).toHaveJSProperty("open", false);
  await variableSummary.click();
  await expect(page.getByRole("combobox", { name: "calibration 当前值", exact: true })).toHaveValue(firstPath);
  await page.getByRole("button", { name: "新建 Case", exact: true }).click();
  await page.getByLabel("Case 名称").fill("Second calibration");
  await page.getByRole("button", { name: "创建", exact: true }).click();
  await expect(selector).not.toHaveValue("default");
  const second = await selector.inputValue();
  await variableSummary.click();
  await selector.selectOption("default");
  await expect(variables).toHaveJSProperty("open", false);
  await selector.selectOption(second);
  await expect(variables).toHaveJSProperty("open", false);
  await variableSummary.click();

  const passes = page.getByLabel("passes 当前值");
  await passes.fill("9");
  const originalVariableInput = await passes.elementHandle();
  const originalCanvasNode = await page.locator('.react-flow__node[data-id="read"]').elementHandle();
  await page.getByRole("combobox", { name: "calibration 当前值", exact: true }).fill(secondPath);
  for (let repeat = 0; repeat < 3; repeat++) {
    await selector.selectOption("default");
    await expect(passes).toHaveValue("2");
    await selector.selectOption(second);
    await expect(passes).toHaveValue("9");
    expect(await passes.evaluate((current, original) => current === original, originalVariableInput)).toBe(true);
    expect(await page.locator('.react-flow__node[data-id="read"]').evaluate((current, original) => current === original, originalCanvasNode)).toBe(true);
  }
  expect((await api(cases)).attempts).toEqual([]);
  await page.getByRole("button", { name: "保存 Case 值" }).click();
  await expect.poll(async () => (await api(cases)).cases[1].values.passes).toBe(9);
  expect((await api(cases)).cases[0].values.passes).toBe(2);
  await api(`${cases}/${second}/values`, "PUT", { revision: 0, values: { passes: 1 } }, 409);
  await api(`${cases}/${second}/values`, "PUT", { revision: 1, values: { passes: "abc" } }, 422);

  // A live ordinary run and Case runs use different snapshot heads.
  const secondOrdinary = await api(`${root}/run`, "POST", {});
  const initialVersions = (await api(cases)).versions.map(v => v.version_id);
  expect(initialVersions).toEqual([secondOrdinary.snapshot_id, ordinary.snapshot_id]);

  await page.getByRole("button", { name: "快照 × Cases", exact: true }).click();
  const matrix = page.getByRole("region", { name: "快照 × Cases" });
  const orderedColumns = () => matrix.locator("thead th[title]").evaluateAll(columns => columns.map(column => column.title));
  await expect.poll(orderedColumns).toEqual(initialVersions);
  await matrix.getByRole("button", { name: `取消星标 ${ordinary.snapshot_id.slice(0, 8)}` }).click();
  await expect.poll(orderedColumns).toEqual([secondOrdinary.snapshot_id]);
  await matrix.getByLabel("显示全部版本").check();
  await expect.poll(orderedColumns).toEqual(initialVersions);
  await matrix.getByRole("button", { name: `星标 ${ordinary.snapshot_id.slice(0, 8)}` }).click();
  await expect(matrix.getByRole("button", { name: `取消星标 ${ordinary.snapshot_id.slice(0, 8)}` })).toBeVisible();
  await matrix.getByLabel("显示全部版本").uncheck();
  await expect.poll(orderedColumns).toEqual(initialVersions);
  await matrix.getByLabel("选择 Default 批测").check();
  await matrix.getByLabel("选择 Second calibration 批测").check();
  await matrix.getByRole("combobox", { name: "批测版本" }).selectOption(ordinary.snapshot_id);
  const browserBatch = page.waitForResponse(response => response.url().endsWith("/cases/batches") && response.request().method() === "POST");
  await matrix.getByRole("button", { name: "全量运行所选 Cases" }).click();
  const sent = await (await browserBatch).json();
  expect(sent.attempts).toHaveLength(2);
  const duplicate = await api(`${cases}/batches`, "POST", {
    batch_id: sent.batch_id, version_id: ordinary.snapshot_id, case_ids: [second, "default", second],
  }, 202);
  expect(duplicate).toEqual(sent);
  // A second distinct request while the cell is live joins the same attempt.
  const concurrent = await api(`${cases}/batches`, "POST", {
    batch_id: randomUUID(), version_id: ordinary.snapshot_id, case_ids: [second],
  }, 202);
  expect(concurrent.attempts[0].attempt_id).toBe(sent.attempts.find(attempt => attempt.case_id === second).attempt_id);
  // Change a Case revision after submission and switch away before it completes.
  await api(`${cases}/${second}/values`, "PUT", { revision: 1, values: { calibration: secondPath, passes: 10 } });
  await api(`${cases}/batches`, "POST", {
    batch_id: randomUUID(), version_id: ordinary.snapshot_id, case_ids: [second],
  }, 409);
  expect(await api(`${cases}/batches`, "POST", {
    batch_id: sent.batch_id, version_id: ordinary.snapshot_id, case_ids: [second, "default"],
  }, 202)).toEqual(sent);
  await selector.selectOption("default");
  await expect(passes).toHaveValue("2");
  const batch = id => api(`${cases}/batches/${id}`);
  await expect.poll(async () => (await batch(sent.batch_id)).attempts.map(a => a.state), { timeout: 30000 }).toEqual(["done", "done"]);
  const executed = await batch(sent.batch_id);
  const named = executed.attempts.find(attempt => attempt.case_id === second);
  expect(named.frozen_values).toEqual({ calibration: secondPath, passes: 9 });
  const namedSnap = await detail(named.snapshot_id);
  expect(namedSnap.case_id).toBe(second);
  const source = namedSnap.jobs.find(job => job.graph_node_id === "read");
  const consumer = namedSnap.jobs.find(job => job.graph_node_id === "check");
  expect(source.params.passes).toBe(9);
  expect(consumer.input_handles.data).toBe(source.output_handles.result);
  expect((await api(`${root}/runs`)).map(row => row.snapshot_id)).toEqual(initialVersions);
  expect((await waitDone(secondOrdinary.snapshot_id)).jobs.map(job => job.state)).toEqual(["done", "done"]);
  expect((await detail(ordinary.snapshot_id)).jobs.map(job => job.job_id)).toEqual(original.jobs.map(job => job.job_id));
  expect((await api(`/api/jobs?include_cases=false&workflow_id=${flow.workflow_id}`)).some(job => job.job_id === source.job_id)).toBe(false);
  await api(`${root}/restore-from-snapshot/${named.snapshot_id}`, "POST", {}, 409);

  // The changed bytes at the same path cause a fresh job plus fresh downstream
  // lineage. Another Case's preparation error does not block this one.
  await writeFile(secondPath, "second changed");
  const invalid = await api(cases, "POST", { name: "Invalid", copy_from: second });
  await api(`${cases}/${invalid.case_id}/values`, "PUT", {
    revision: 0, values: { calibration: join(inputs, "missing.txt"), passes: 3 },
  });
  const retry = await api(`${cases}/batches`, "POST", {
    batch_id: randomUUID(), version_id: ordinary.snapshot_id, case_ids: [invalid.case_id, second],
  }, 202);
  await expect.poll(async () => (await batch(retry.batch_id)).attempts.map(a => a.state).sort(), { timeout: 30000 }).toEqual(["done", "failed"]);
  const retried = (await batch(retry.batch_id)).attempts.find(a => a.case_id === second);
  const newSnap = await detail(retried.snapshot_id);
  const newSource = newSnap.jobs.find(job => job.graph_node_id === "read");
  expect(newSource.job_id).not.toBe(source.job_id);
  expect(newSnap.jobs.find(job => job.graph_node_id === "check").input_handles.data).toBe(newSource.output_handles.result);
  const artifact = await api(`/api/handles/${newSource.output_handles.result}`);
  expect(await (await fetch(base + artifact.proxy_url)).text()).toBe("second changed:10");
  const historicalArtifact = await api(`/api/handles/${source.output_handles.result}`);
  expect(await (await fetch(base + historicalArtifact.proxy_url)).text()).toBe("second:9");
  await selector.selectOption(second);
  await expect(passes).toHaveValue("10");
  // The toolbar uses the selected Case with a separately frozen draft version.
  const draftBatchResponse = page.waitForResponse(response => response.url().endsWith("/cases/batches") && response.request().method() === "POST");
  await page.getByRole("button", { name: "运行流程", exact: true }).click();
  const draftBatch = await (await draftBatchResponse).json();
  const draftVersion = draftBatch.attempts[0].version_id;
  expect(draftVersion).not.toBe(ordinary.snapshot_id);
  await selector.selectOption("default");
  await expect(passes).toHaveValue("2");
  await expect.poll(async () => (await batch(draftBatch.batch_id)).attempts[0].state, { timeout: 30000 }).toBe("done");
  expect((await api(cases)).versions.map(version => version.version_id)).toEqual([draftVersion, ordinary.snapshot_id]);

  // Same package/version string with different code is rejected before any job.
  const worker = join(workspace, "packs", "cases-live-read@0.0.1", "run.py");
  await writeFile(worker, (await readFile(worker, "utf8")) + "\n# changed code identity\n");
  const incompatible = await api(`${cases}/batches`, "POST", {
    batch_id: randomUUID(), version_id: ordinary.snapshot_id, case_ids: [second],
  }, 202);
  await expect.poll(async () => (await batch(incompatible.batch_id)).attempts[0].state, { timeout: 30000 }).toBe("failed");
  const rejected = (await batch(incompatible.batch_id)).attempts[0];
  expect(rejected.snapshot_id).toBeNull();
  expect(rejected.error).toMatch(/code identity/);
  if (originalBytes) expect(await readFile(originalFile)).toEqual(originalBytes);
  // Renaming a shared declaration preserves the Case override and old runs.
  await page.getByRole("button", { name: "编辑变量 passes" }).click();
  await page.getByRole("button", { name: "改名", exact: true }).click();
  await page.getByLabel("passes 新名称").fill("calibration_passes");
  await page.getByRole("button", { name: "保存名称", exact: true }).click();
  await selector.selectOption(second);
  await expect(page.getByLabel("calibration_passes 当前值", { exact: true })).toHaveValue("10");
  expect((await detail(named.snapshot_id)).graph.variable_values.passes).toBe(9);
  expect(errors).toEqual([]);
  console.log("Cases live acceptance passed");
} finally {
  await browser.close();
}
