import { afterEach, expect, it, vi } from "vitest";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.resetModules();
});

async function setup(accept = true) {
  vi.useFakeTimers();
  const window = {
    setTimeout, clearTimeout, location: { origin: "http://127.0.0.1" }, addEventListener: vi.fn(), dispatchEvent: vi.fn(),
  };
  let seq = 0;
  vi.stubGlobal("window", window);
  vi.stubGlobal("crypto", { randomUUID: () => String(++seq) });
  const fetch = vi.fn(async (url: string, _: RequestInit) => {
    return url.endsWith("/enabled")
      ? new Response(JSON.stringify({ enabled: true }))
      : new Response(null, { status: accept ? 204 : 403 });
  });
  vi.stubGlobal("fetch", fetch);
  const timing = await import("./runTiming");
  timing.initRunTiming();
  await vi.advanceTimersByTimeAsync(0);
  const operation = timing.startRunTiming("11111111-1111-4111-8111-111111111111", "node", 10)!;
  expect(operation).toBeDefined();
  expect(timing.startRunTiming(operation.workflow_id, "../private/path", 10)).toBeUndefined();
  return { timing, operation, fetch, window };
}

it("joins an early WS paint to the exact request and flushes timeout and late acknowledgement", async () => {
  const { timing, operation, fetch } = await setup();
  timing.trackRunRequest("wire", operation, "request");
  timing.reportRunTiming(operation, "timeout", { ui_timeout_ms: 45000 });
  const view = {
    workflowId: operation.workflow_id, nodeId: operation.graph_node_id,
    snapshotId: "22222222-2222-4222-8222-222222222222", jobId: "job",
  };
  timing.reportRunningTiming(view, 45020);
  timing.reportRunningCommit({ ...view, snapshotId: "33333333-3333-4333-8333-333333333333" }, 45021);
  timing.reportRunningCommit(view, 45030);
  timing.linkRunJob("wire", "job");
  timing.linkRunJob("wire", "job");
  timing.reportRunTiming(operation, "summary", { job_id: "job", outcome: "accepted" });
  expect(fetch).toHaveBeenCalledTimes(1);
  await vi.advanceTimersByTimeAsync(1500);
  const rows = JSON.parse(String(fetch.mock.calls[1][1].body));
  expect(rows.map((row: { event: string }) => row.event)).toEqual(["timeout", "link", "running", "visual", "summary"]);
  expect(rows[0]).toMatchObject({ request_id: "request", timing_id: "wire" });
  expect(rows[3]).toMatchObject({ request_id: "request", job_id: "job", snapshot_id: view.snapshotId, visual_source: "react_commit", input_to_dom_running_ms: 45020 });
  expect(new Set(rows.map((row: { operation_id: string }) => row.operation_id)).size).toBe(1);
});

it("bounds batches and carries drop counts forward after permanent rejection", async () => {
  const { timing, operation, fetch } = await setup(false);
  for (let index = 0; index < 70; index++) {
    timing.reportRunTiming(operation, "summary", { click_to_save_ms: index });
  }
  await vi.advanceTimersByTimeAsync(3000);
  const first = JSON.parse(String(fetch.mock.calls[1][1].body));
  const second = JSON.parse(String(fetch.mock.calls[2][1].body));
  expect(first).toHaveLength(6);
  expect(first[0]).toMatchObject({ click_to_save_ms: 6, dropped: 6 });
  expect(second[0]).toMatchObject({ click_to_save_ms: 12, dropped: 12 });
});

it("sends one small best-effort batch on page exit", async () => {
  const { timing, operation, fetch, window } = await setup();
  const sendBeacon = vi.fn(() => false);
  vi.stubGlobal("navigator", { sendBeacon });
  for (let index = 0; index < 7; index++) {
    timing.reportRunTiming(operation, "timeout", { ui_timeout_ms: 45_000 });
  }
  const [, pagehide] = window.addEventListener.mock.calls[0];
  pagehide();
  expect(sendBeacon).toHaveBeenCalledTimes(1);
  await vi.advanceTimersByTimeAsync(1500);
  const rows = JSON.parse(String(fetch.mock.calls[1][1].body));
  expect(rows).toHaveLength(6);
});

it.each(["warm", "inflight"] as const)("labels %s prepare and keeps the original prepare ID", async source => {
  const { operation, fetch } = await setup();
  const { dispatchNode, warmNodePreparation } = await import("./api");
  let finishPrepare!: (response: Response) => void;
  fetch.mockImplementation(async url => {
    if (url.includes("/prepare?")) return new Promise(resolve => { finishPrepare = resolve; });
    if (url.includes("/dispatch/")) return new Response(JSON.stringify({ job_id: "test-job" }));
    return new Response(null, { status: 204 });
  });
  const preparation = warmNodePreparation("workflow", "node");
  const ready = () => finishPrepare(new Response(JSON.stringify({ token: "test-token" })));
  if (source === "warm") {
    ready();
    await preparation;
  }
  const dispatch = dispatchNode("workflow", "node", { timing: operation });
  if (source === "inflight") ready();
  await Promise.all([preparation, dispatch]);
  await vi.advanceTimersByTimeAsync(1500);
  const [, prepare] = fetch.mock.calls.find(([url]) => url.includes("/prepare?"))!;
  const [, upload] = fetch.mock.calls.find(([url]) => url.endsWith("/run-timing"))!;
  const rows = JSON.parse(String(upload.body));
  const row = rows.find((item: {event: string}) => item.event === "attempt");
  expect(row.prepare_source).toBe(source);
  expect(row.prepare_id).toBe(new Headers(prepare.headers).get("X-HoloLab-Timing-ID"));
  expect(upload.body).not.toContain("test-token");
  expect(fetch.mock.calls.filter(([url]) => url.includes("/prepare?"))).toHaveLength(1);
});

it("retries the same telemetry bytes after 429, network failure and five-second timeouts", async () => {
  const { timing, operation, fetch, window } = await setup();
  let calls = 0;
  fetch.mockImplementation(async (_, request) => {
    calls++;
    if (calls === 1) return new Response(null, { status: 429, headers: { "Retry-After": "2" } });
    if (calls === 2) throw new TypeError("private-url");
    if (calls === 3) return new Promise((_, reject) => {
      request.signal!.addEventListener("abort", () => reject(new DOMException("abort", "AbortError")));
    });
    return new Response(null, { status: 204 });
  });
  timing.reportRunTiming(operation, "timeout", { ui_timeout_ms: 45000 });
  await vi.advanceTimersByTimeAsync(1499);
  expect(calls).toBe(0);
  await vi.advanceTimersByTimeAsync(2000);
  expect(calls).toBe(1);
  await vi.advanceTimersByTimeAsync(17000);
  expect(calls).toBe(4);
  const uploads = fetch.mock.calls.slice(1);
  expect(uploads.every(([url]) => url === "/api/diagnostics/run-timing")).toBe(true);
  expect(new Set(uploads.map(([, init]) => init.body)).size).toBe(1);
  const outcomes = window.dispatchEvent.mock.calls.map(([event]) => event.detail);
  expect(outcomes.map(row => row.reason)).toEqual(["http", "network", "timeout", "accepted"]);
  expect(JSON.stringify(outcomes)).not.toContain("private-url");
});

it("does not retry invalid events in a partially accepted upload", async () => {
  const { timing, operation, fetch, window } = await setup();
  fetch.mockResolvedValue(new Response(null, { status: 200, headers: { "X-HoloLab-Rejected-Events": "1" } }));
  timing.reportRunTiming(operation, "timeout", { ui_timeout_ms: 45000 });
  timing.reportRunTiming(operation, "summary", { outcome: "accepted" });
  await vi.advanceTimersByTimeAsync(20000);
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(window.dispatchEvent.mock.calls[0][0].detail).toMatchObject({ reason: "partial", lost: 1 });
});

it("gives up after four failed attempts and preserves its bounded queue", async () => {
  const { timing, operation, fetch, window } = await setup();
  fetch.mockResolvedValue(new Response(null, { status: 503 }));
  timing.reportRunTiming(operation, "timeout", { ui_timeout_ms: 45000 });
  await vi.advanceTimersByTimeAsync(25000);
  expect(fetch).toHaveBeenCalledTimes(5);
  expect(window.dispatchEvent.mock.calls.at(-1)?.[0].detail).toMatchObject({ status: 503, attempt: 4, lost: 1 });
});

it("keeps gateway timing when Chromium has no resource entry for the run", async () => {
  const { operation, fetch } = await setup();
  const { dispatchNode } = await import("./api");
  vi.spyOn(performance, "getEntriesByName").mockReturnValue([]);
  fetch.mockImplementation(async (url, init) => {
    if (url.includes("/prepare?")) {
      expect(new Headers(init.headers).get("X-HoloLab-Preparation-Response")).toBe("dispatch");
      return new Response(JSON.stringify({ token: "prepare-token" }), {
        headers: {"Server-Timing": "other;dur=50, gateway;dur=12.7"},
      });
    }
    if (url.includes("/dispatch/")) return new Response(JSON.stringify({ job_id: "test-job" }), {
      headers: {"Server-Timing": "gateway;dur=31.1"},
    });
    return new Response(null, { status: 204 });
  });
  try {
    await dispatchNode("workflow", "node", { timing: operation });
    await vi.advanceTimersByTimeAsync(1500);
    const [, upload] = fetch.mock.calls.find(([url]) => url.endsWith("/run-timing"))!;
    const attempt = JSON.parse(String(upload.body)).find((row: {event: string}) => row.event === "attempt");
    expect(attempt).toMatchObject({ gateway_ms: 31.1, prepare_gateway_ms: 12.7 });
    expect(attempt.queueing_ms).toBeUndefined();
    expect(attempt.prepare_queueing_ms).toBeUndefined();
    expect(fetch.mock.calls.filter(([url]) => url.includes("/dispatch/"))).toHaveLength(1);
  } finally {
    vi.restoreAllMocks();
  }
});

it("keeps commit time when the visible frame is delayed", async () => {
  const { timing, operation, fetch, window } = await setup();
  vi.stubGlobal("document", { visibilityState: "visible" });
  const requestAnimationFrame = vi.fn(() => 1);
  Object.assign(window, { requestAnimationFrame, cancelAnimationFrame: vi.fn() });
  const view = {
    workflowId: operation.workflow_id, nodeId: operation.graph_node_id,
    snapshotId: "22222222-2222-4222-8222-222222222222", jobId: "job",
  };
  timing.trackRunRequest("wire", operation, "request");
  timing.linkRunJob("wire", view.jobId, { at: 45, snapshotId: view.snapshotId });
  timing.reportRunningTiming(view, 50);
  timing.reportRunningCommit(view, 60);
  timing.reportRunningCommit(view, 70);
  await vi.advanceTimersByTimeAsync(1500);
  const rows = JSON.parse(String(fetch.mock.calls[1][1].body));
  const visual = rows.find((row: { event: string }) => row.event === "visual");
  expect(visual).toMatchObject({
    visual_source: "react_commit", ws_visibility: "visible", commit_visibility: "visible",
    ws_running_to_dom_ms: 10, input_to_dom_running_ms: 50,
  });
  expect(visual).not.toHaveProperty("dom_commit_to_frame_ms");
  expect(requestAnimationFrame).toHaveBeenCalledTimes(1);
});
