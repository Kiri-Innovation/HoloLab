// Run with scripts/test-cases-live.py --manual. All jobs use local CPU fixtures.
import { chromium, expect } from "@playwright/test";
import { randomUUID } from "node:crypto";
import { writeFile } from "node:fs/promises";
import { join } from "node:path";

const base = process.env.HOLOLAB_CASES_TEST_URL;
const workspace = process.env.HOLOLAB_CASES_TEST_DATA;
if (!workspace || !/^http:\/\/127\.0\.0\.1:\d+$/.test(base ?? "")) throw Error("Use the isolated launcher");
async function api(path, method = "GET", body, status = 200) {
  const response = await fetch(base + path, {
    method, ...(body === undefined ? {} : {
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    }),
  });
  const result = await response.json();
  expect(response.status, JSON.stringify({ path, result })).toBe(status);
  return result;
}

const [compute] = await api("/api/nodes");
expect(compute.node_name).toBe("hololab-cases-test");
const alpha = join(workspace, "manual-alpha.txt");
const bravo = join(workspace, "manual-bravo.txt");
await writeFile(alpha, "alpha");
await writeFile(bravo, "bravo");
const node = (id, pack, x, y, params = {}, param_bindings = {}) => ({
  id, algorithm_name: `community/cases-live-${pack}`, algorithm_version: "0.0.1",
  assigned_node_id: compute.node_id, position: { x, y }, params, param_bindings,
});
const graph = {
  nodes: [
    node("source", "read", 60, 100, {}, { filename: "path", passes: "passes" }),
    node("output", "check", 440, 100, { suffix: ":output" }),
  ],
  variables: { path: { type: "path" }, passes: { type: "int" } },
  variable_values: { path: alpha, passes: 2 },
  edges: [{ id: "wire", source: "source", sourceHandle: "result", target: "output", targetHandle: "data" }],
  case_preview_nodes: { input: "source", output: "output" },
};
const { workflows_dir: parent_dir } = await api("/api/workflow-files/config");
const workflow = await api("/api/workflow-files", "POST", { parent_dir, name: "Manual Case fixture" });
const { related } = await api(`/api/resolve?${new URLSearchParams({ ref: `hololab://workflow/${workflow.id}` })}`);
const root = related.workflow;
const cases = related.cases;
async function save() {
  const draft = await api(`${root}?canvas=true`);
  await api(`${root}/content`, "PUT", {
    id: workflow.id, name: draft.name, formatVersion: 1, expected_mtime: draft.mtime, base_rev: draft.rev, graph,
  });
}
await save();
const [alphaCase] = (await api(cases)).cases;
const alphaId = alphaCase.case_id;
const { revision: alphaRevision } = await api(`${cases}/${alphaId}/values`, "PUT", {
  revision: alphaCase.revision, values: { path: alpha, passes: 2 },
});
await api(`${cases}/${alphaId}/values`, "PUT", {
  revision: alphaCase.revision, values: { path: bravo, passes: 99 },
}, 409);
const legacy = await api(`${root}/run`, "POST", {});
const legacyPreview = `${cases}/previews/${legacy.snapshot_id}?case_id=default&version_id=${legacy.snapshot_id}&input_node=source`;
await api(legacyPreview, "GET", undefined, 404);
const named = await api(cases, "POST", { name: "Bravo" });
const cid = named.case_id;
const override = { path: bravo, passes: 7 };
const { revision } = await api(`${cases}/${cid}/values`, "PUT", { revision: named.revision, values: override });
const requestFor = (case_revision, version_id = null) => ({ batch_id: randomUUID(), case_revision, version_id });
const run = (id, target, body, status = 202) => api(`${cases}/${id}/nodes/${target}/run`, "POST", body, status);
const batch = receipt => api(`${cases}/batches/${receipt.batch_id}`);
const snapshot = id => api(`/api/snapshots/${id}`);
const terminal = ["done", "failed", "cancelled", "interrupted"];
async function complete(receipt, state = "done") {
  await expect.poll(async () => (await batch(receipt)).attempts.every(a => terminal.includes(a.state)),
    { timeout: 45000, intervals: [200, 500] }).toBe(true);
  const { attempts: [result] } = await batch(receipt);
  expect(result.state, JSON.stringify(result)).toBe(state);
  return result;
}
const jobs = async result => Object.fromEntries((await snapshot(result.snapshot_id)).jobs.map(job => [job.graph_node_id, job]));
async function bytes(job) {
  const handle = await api(`/api/handles/${job.output_handles.result}`);
  return await (await fetch(base + handle.proxy_url)).text();
}

const missing = await complete(await run(cid, "output", requestFor(revision)), "failed");
expect(missing.snapshot_id).toBeNull();
expect(missing.error).toContain("上游节点 source");
await run(cid, "source", requestFor(0), 409);

const browser = await chromium.launch({
  executablePath: process.env.HOLOLAB_CASES_TEST_CHROME || undefined, args: ["--no-sandbox"],
});
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  await page.goto(`${base}/w/${workflow.id}`);
  const selector = page.getByRole("button", { name: /^当前 Case/ });
  const toolbar = page.locator(".hl-case-selector");
  const expectCompactToolbar = async () => {
    await expect(toolbar.getByRole("status")).toHaveCount(0);
    await expect(toolbar.getByRole("button")).toHaveCount(2);
    expect(await toolbar.evaluate(el => {
      const row = el.getBoundingClientRect();
      const children = [...el.children].map(child => child.getBoundingClientRect());
      const height = Math.max(...children.map(child => child.height));
      const css = getComputedStyle(el);
      const paddingAndBorder = ["paddingTop", "paddingBottom", "borderTopWidth", "borderBottomWidth"]
        .reduce((total, key) => total + parseFloat(css[key]), 0);
      return Math.abs(row.height - height - paddingAndBorder) <= 1;
    })).toBe(true);
  };
  const choose = async name => {
    await selector.click();
    await page.getByRole("button", { name, exact: true }).click();
    await expect(selector).toContainText(name);
  };
  const card = id => page.locator(`.react-flow__node[data-id="${id}"]`);
  await expect(selector).toContainText(alphaCase.name);
  const click = async (caseID, target) => {
    const request = page.waitForResponse(res =>
      new URL(res.url()).pathname.endsWith(`/cases/${caseID}/nodes/${target}/run`) && res.request().method() === "POST");
    await card(target).getByRole("button", { name: /^(重新)?运行$/ }).click();
    const response = await request;
    expect(response.status(), await response.text()).toBe(202);
    return await response.json();
  };
  const alphaReceipt = await click(alphaId, "source");
  if (process.env.HOLOLAB_RUN_TIMING === "1") {
    await expect.poll(async () => {
      const report = await api(`/api/diagnostics/run-timing?request_id=${alphaReceipt.batch_id}`);
      return report.events.map(event => event.event);
    }, { timeout: 15000 }).toContain("visual");
  }
  await choose("Bravo");
  const secondMissing = await complete(await run(cid, "output", requestFor(revision)), "failed");
  expect(secondMissing.snapshot_id).toBeNull();
  const source = await click(cid, "source");
  const duplicate = await run(cid, "source", requestFor(revision, source.attempts[0].version_id));
  expect(duplicate.attempts[0].attempt_id).toBe(source.attempts[0].attempt_id);
  expect(["queued", "running"]).toContain((await batch(source)).attempts[0].state);
  await expectCompactToolbar();
  await page.reload();
  await expect(selector).toContainText("Bravo");
  const alphaRun = await complete(alphaReceipt);
  const bravoRun = await complete(source);
  expect(alphaRun.case_revision).toBe(String(alphaRevision));
  const aJobs = await jobs(alphaRun);
  const bJobs = await jobs(bravoRun);
  expect(Object.keys(aJobs)).toEqual(["source"]);
  expect(Object.keys(bJobs)).toEqual(["source"]);
  expect(await bytes(aJobs.source)).toBe("alpha:2");
  expect(await bytes(bJobs.source)).toBe("bravo:7");
  const outputReceipt = await click(cid, "output");
  const outputRun = await complete(outputReceipt);
  const outputJobs = await jobs(outputRun);
  expect(outputJobs.source.job_id).toBe(bJobs.source.job_id);
  expect(outputJobs.output.input_handles.data).toBe(bJobs.source.output_handles.result);
  expect(await bytes(outputJobs.output)).toBe("bravo:7:output");
  if (process.env.HOLOLAB_RUN_TIMING === "1") {
    const timingQuery = `/api/diagnostics/run-timing?job_id=${outputJobs.output.job_id}`;
    await expect.poll(async () => {
      const report = await api(timingQuery);
      return report.events.map(event => event.event);
    }, { timeout: 15000 }).toEqual(expect.arrayContaining(["attempt", "summary", "link", "running"]));
    const report = await api(timingQuery);
    const operation = new Set(report.events.map(event => event.operation_id));
    expect(operation.size).toBe(1);
    expect(report.events.every(event => event.run_path === "case_node")).toBe(true);
    expect(report.verified_submissions).toEqual([expect.objectContaining({
      job_id: outputJobs.output.job_id, request_id: outputReceipt.batch_id,
    })]);
    expect(report.events.find(event => event.event === "attempt").gateway_ms).toBeGreaterThanOrEqual(0);
    console.log(JSON.stringify({ caseTimingEvents: report.events.map(event => event.event),
      attempt: report.events.find(event => event.event === "attempt").gateway_ms,
      verified: report.verified_submissions.length }));
  }
  await expectCompactToolbar();
  await page.getByRole("tab", { name: "Runs", exact: true }).click();
  const runRow = page.locator(`[data-hl-run-id="${outputRun.snapshot_id}"]`);
  await expect(runRow).toContainText("单节点 · 完成");
  const detail = await snapshot(outputRun.snapshot_id);
  expect(detail.parent_snapshot_id).toBe(bravoRun.snapshot_id);
  expect(detail.case_evidence).toMatchObject({
    target_node_id: "output", mode: "manual",
    inherited_nodes: [{ graph_node_id: "source", origin_snapshot_id: bravoRun.snapshot_id }],
  });
  const preview = `${cases}/previews/${outputRun.snapshot_id}?version_id=${outputRun.version_id}&input_node=source&output_node=output`;
  expect(await api(`${preview}&case_id=${cid}`)).toMatchObject({
    input: { job_id: bJobs.source.job_id }, output: { job_id: outputJobs.output.job_id },
  });
  await api(`${preview}&case_id=${alphaId}`, "GET", undefined, 404);
  const pool = await api(related.run_pool);
  expect(pool).toEqual(expect.arrayContaining([
    expect.objectContaining({ snapshot_id: legacy.snapshot_id, case_id: null }),
    expect.objectContaining({ snapshot_id: outputRun.snapshot_id, case_id: cid, state: "partial" }),
  ]));
  expect((await api(`${root}/runs?case_id=${alphaId}`)).every(item => item.case_id === alphaId)).toBe(true);
  const request = requestFor(revision, outputRun.version_id);
  const rerun = await run(cid, "source", request);
  expect(await run(cid, "source", request)).toEqual(rerun);
  await run(cid, "output", request, 409);
  const changed = await complete(rerun);
  expect(Object.keys(await jobs(changed))).toEqual(["source"]);
  expect((await snapshot(changed.snapshot_id)).parent_snapshot_id).toBe(outputRun.snapshot_id);

  const batchResult = await complete(await api(`${cases}/batches`, "POST", {
    mode: "incremental", version_id: outputRun.version_id, case_ids: [cid], batch_id: randomUUID(),
  }, 202));
  expect(Object.keys(await jobs(batchResult)).sort()).toEqual(["output", "source"]);
  expect((await snapshot(batchResult.snapshot_id)).parent_snapshot_id).toBe(changed.snapshot_id);
  graph.nodes[1].params.suffix = "fail";
  await save();
  const newVersionMissing = await complete(await run(cid, "output", requestFor(revision)), "failed");
  expect(newVersionMissing.version_id).not.toBe(outputRun.version_id);
  expect(newVersionMissing.snapshot_id).toBeNull();
  const nextRevision = (await api(`${cases}/${cid}/values`, "PUT", {
    revision, values: { ...override, passes: 8 },
  })).revision;
  const revisionMissing = await complete(await run(cid, "output", requestFor(nextRevision, outputRun.version_id)), "failed");
  expect(revisionMissing.snapshot_id).toBeNull();

  const cancelledRun = await run(cid, "source", requestFor(nextRevision));
  let jobId;
  await expect.poll(async () => {
    const item = (await batch(cancelledRun)).attempts[0];
    if (!item.snapshot_id) return null;
    jobId = (await jobs(item)).source?.job_id;
    return jobId || null;
  }, { intervals: [100], timeout: 10000 }).not.toBeNull();
  await api(`/api/jobs/${jobId}/cancel`, "POST", {});
  await complete(cancelledRun, "cancelled");
  await complete(await run(cid, "source", requestFor(nextRevision)));
  const failed = await complete(await run(cid, "output", requestFor(nextRevision)), "failed");
  expect((await jobs(failed)).output.state).toBe("failed");

  await page.reload();
  await expect(selector).toContainText("Bravo");
  await expectCompactToolbar();
  await page.getByRole("tab", { name: "Workflow", exact: true }).click();
  const variables = page.locator("#hl-left-panel-workflow .hl-workflow-variables-panel");
  await expect(variables.getByRole("button", { name: "passes 使用默认值" })).toHaveCount(0);
  await variables.getByRole("button", { name: "编辑变量 passes" }).click();
  const declaration = page.getByRole("dialog", { name: "passes", exact: true });
  await declaration.getByRole("textbox", { name: "passes 默认值" }).fill("11");
  await declaration.getByRole("button", { name: "使用默认值", exact: true }).click();
  await expect(declaration.getByRole("button", { name: "使用默认值", exact: true })).toBeDisabled();
  await declaration.getByRole("button", { name: "关闭变量编辑" }).click();
  const saveValues = variables.getByRole("button", { name: "保存 Case 值" });
  await expect(saveValues).toHaveAttribute("data-tooltip", "保存 Case 值");
  await saveValues.click();
  await expect.poll(async () => (await api(cases)).cases.find(row => row.case_id === cid).values)
    .toEqual({ path: bravo });
  await expect(variables.getByRole("textbox", { name: "passes 当前值" })).toHaveValue("11");
  await choose(alphaCase.name);
  await expect(variables.getByRole("textbox", { name: "passes 当前值" })).toHaveValue("2");
  await choose("Bravo");
  const bundle = await api(`${root}/content`);
  expect(bundle.formatVersion).toBe(2);
  expect(bundle.graph.variables.passes.default).toBe(11);
  expect(bundle.cases).toEqual((await api(cases)).cases);
  const imported = { ...bundle, id: randomUUID(), name: "Imported case bundle" };
  const importFile = join(parent_dir, "imported-case-bundle.workflow");
  await writeFile(importFile, JSON.stringify(imported));
  await api("/api/workflow-files/open", "POST", { path: importFile });
  const importedState = await api(`/api/workflows/${imported.id}/cases`);
  expect(importedState.cases).toEqual(bundle.cases);
  expect(importedState.attempts).toHaveLength(0);

  const frozenCase = await api(cases, "POST", { name: "Freeze check", copy_from: alphaId });
  const freeze = await api(`${cases}/batches`, "POST", {
    mode: "full", version_id: outputRun.version_id, case_ids: [frozenCase.case_id], batch_id: randomUUID(),
  }, 202);
  await api(`${cases}/${frozenCase.case_id}/values`, "PUT", {
    revision: frozenCase.revision, values: { path: bravo, passes: 99 },
  });
  const immutable = await complete(freeze);
  expect(immutable.frozen_values).toEqual({ path: alpha, passes: 2 });
  expect(await bytes((await jobs(immutable)).output)).toBe("alpha:2:output");

  await page.setViewportSize({ width: 480, height: 800 });
  await expectCompactToolbar();
  await page.getByRole("button", { name: "快照 × Cases" }).click();
  const matrix = page.getByRole("dialog", { name: "快照 × Cases" });
  const cell = matrix.locator(`td[title="${failed.attempt_id}"]`);
  await expect(cell.getByRole("button", { name: /查看 Run · 单节点失败/ })).toBeVisible();
  await cell.getByText("⋯", { exact: true }).click();
  await expect(cell.getByText(failed.error, { exact: true })).toBeVisible();
  if (process.env.HOLOLAB_CASES_SCREENSHOT) await page.screenshot({ path: process.env.HOLOLAB_CASES_SCREENSHOT });
} finally {
  await browser.close();
}
console.log("Manual Cases browser and execution acceptance passed");
