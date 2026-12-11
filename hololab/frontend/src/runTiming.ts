import { newId } from "./newId";

const endpoint = "/api/diagnostics/run-timing";
const capacity = 64;
const batchSize = 6;
const linkLifetime = 10 * 60_000;
const uuidFormat = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const nodeFormat = /^[A-Za-z0-9_-]{1,96}$/;
type Measure = number | boolean | string | undefined;
export type RunOperation = {
  workflow_id: string;
  graph_node_id: string;
  page_id: string;
  operation_id: string;
  run_path?: "case_node";
};
type Kind = "summary" | "attempt" | "timeout" | "visual" | "running" | "link";
type Event = RunOperation & { event: Kind } & Record<string, Measure>;

const maxAttempts = 4;
const retryable = new Set([408, 429, 500, 502, 503, 504]);
type Batch = {
  body: string;
  count: number;
  previousDrops: number;
  operationId?: string;
  requestId?: string;
  attempts: number;
};
type UploadReason = "accepted" | "partial" | "http" | "timeout" | "network" | "protocol" | "config" | "beacon";

function observeUpload(reason: UploadReason, status: number, count: number, attempt: number,
  lost: number, batch?: Batch) {
  const detail = {
    reason, status, count, attempt, lost,
    operation_id: batch?.operationId, request_id: batch?.requestId,
  };
  window.dispatchEvent(new CustomEvent("hololab-run-timing-upload", { detail }));
  if (lost || reason === "config" || reason === "beacon") console.warn("[hololab run timing upload]", detail);
}

class TimingQueue {
  private rows: Event[] = [];
  private dropped = 0;
  private timer: number | undefined;
  private active: Batch | undefined;
  private exitOffered = false;

  push(row: Event) {
    if (this.rows.length + (this.active?.count ?? 0) >= capacity) {
      this.rows.shift();
      this.drop(1);
    }
    this.rows.push(row);
    if (!this.active) this.schedule(1500);
  }

  private drop(count: number) {
    this.dropped = Math.min(1_000_000, this.dropped + count);
  }

  private schedule(delay: number) {
    if (this.timer !== undefined || (!this.active && !this.rows.length)) return;
    this.timer = window.setTimeout(() => {
      this.timer = undefined;
      void this.flush();
    }, delay);
  }

  private batch(rows: Event[], drops: number): Batch {
    const operationId = rows[0]?.operation_id;
    const requestId = rows.find(row => row.request_id)?.request_id;
    return {
      count: rows.length,
      previousDrops: drops,
      operationId: uuidFormat.test(operationId ?? "") ? operationId : undefined,
      requestId: typeof requestId === "string" && uuidFormat.test(requestId) ? requestId : undefined,
      body: JSON.stringify(rows.map((row, index) => index === 0 && drops ? { ...row, dropped: drops } : row)),
      attempts: 0,
    };
  }

  private async flush() {
    if (!this.active) {
      this.active = this.batch(this.rows.splice(0, batchSize), this.dropped);
      this.dropped = 0;
    }
    const batch = this.active;
    batch.attempts++;
    const controller = new AbortController();
    const deadline = window.setTimeout(() => controller.abort(), 5000);
    let reason: UploadReason = "http";
    let status = 0;
    let retry = false;
    let retryAfter = 0;
    let lost = batch.count;
    try {
      const result = await fetch(endpoint, {
        method: "POST", credentials: "same-origin", redirect: "error",
        headers: { "Content-Type": "application/json" }, body: batch.body, signal: controller.signal,
      });
      status = result.status;
      const rejected = Number(result.headers.get("X-HoloLab-Rejected-Events"));
      if (status === 204 && rejected === 0) {
        lost = 0;
        reason = "accepted";
      } else if (status === 200 && Number.isInteger(rejected) && rejected > 0 && rejected < batch.count) {
        lost = rejected;
        reason = "partial";
      } else if (result.ok) {
        retry = true;
        reason = "protocol";
      } else {
        retry = retryable.has(status);
        const seconds = Number(result.headers.get("Retry-After"));
        if (Number.isFinite(seconds) && seconds > 0) retryAfter = Math.min(60, seconds) * 1000;
      }
    } catch {
      reason = controller.signal.aborted ? "timeout" : "network";
      retry = true;
    } finally {
      window.clearTimeout(deadline);
    }
    if (retry && batch.attempts < maxAttempts) {
      this.schedule(Math.max(retryAfter, 1000 * 2 ** (batch.attempts - 1)) + Math.random() * 250);
      observeUpload(reason, status, batch.count, batch.attempts, 0, batch);
      return;
    }
    if (lost) this.drop(lost + (reason === "partial" ? 0 : batch.previousDrops));
    this.active = undefined;
    this.schedule(1500);
    observeUpload(reason, status, batch.count, batch.attempts, lost, batch);
  }

  exit = () => {
    if (this.exitOffered) return;
    const batch = this.active ?? this.batch(this.rows.slice(0, batchSize), this.dropped);
    if (!batch.count) return;
    this.exitOffered = true;
    try {
      if (navigator.sendBeacon(endpoint, new Blob([batch.body], { type: "application/json" }))) return;
    } catch {
      // Keep queued rows and stable identities if this page is restored.
    }
    observeUpload("beacon", 0, batch.count, batch.attempts, 0, batch);
  };
}

const queue = new TimingQueue();
let pageId: string | undefined;
let initialized = false;

export function initRunTiming() {
  if (initialized) return;
  initialized = true;
  void fetch(endpoint + "/enabled", { credentials: "same-origin", cache: "no-store", redirect: "error" })
    .then(async response => {
      if (!response.ok) {
        observeUpload("config", response.status, 0, 1, 0);
        return;
      }
      if ((await response.json()).enabled === true) {
        pageId = newId();
        observeLongTasks();
        window.addEventListener("pagehide", queue.exit);
      }
    }).catch(() => observeUpload("config", 0, 0, 1, 0));
}

export function runTimingEnabled() { return pageId !== undefined; }

export function startRunTiming(workflow_id: string, graph_node_id: string, inputAt: number, runPath?: "case_node"): RunOperation | undefined {
  // Legacy graph IDs can be arbitrary strings. Skip diagnostics for IDs
  // outside the wire allowlist so they cannot take down a whole batch.
  if (!pageId || !uuidFormat.test(workflow_id) || !nodeFormat.test(graph_node_id)) return;
  const operation = { workflow_id, graph_node_id, page_id: pageId, operation_id: newId(), ...(runPath ? { run_path: runPath } : {}) };
  clickTimes.set(operation, inputAt);
  return operation;
}

export function reportRunTiming(operation: RunOperation | undefined, event: Kind, fields: Record<string, Measure>) {
  if (!operation) return;
  // Only explicit call-site fields can reach this queue. Drop invalid durations
  // individually, so one unavailable browser measurement cannot erase a batch.
  const values = Object.fromEntries(Object.entries(fields).filter(([key, value]) =>
    value !== undefined && (typeof value !== "number" || (Number.isFinite(value)
      && value <= 600_000 && value >= (key.startsWith("rest_response_to_") ? -600_000 : 0))),
  ));
  const attempt = event === "timeout" ? currentAttempt.get(operation) : undefined;
  queue.push({ ...operation, event, ...attempt, ...values });
}

type Attempt = { operation: RunOperation; request_id: string; expires: number };
const pending = new Map<string, Attempt>();
const currentAttempt = new WeakMap<RunOperation, { timing_id: string; request_id: string }>();
type JobAttempt = Attempt & { runningReported?: boolean; visualReported?: boolean };
const jobs = new Map<string, JobAttempt>();
const responses = new Map<string, { at: number; snapshotId: string }>();
const runningSnapshots = new Map<string, string>();
type Presentation = {
  workflowId: string;
  nodeId: string;
  snapshotId: string;
  jobId: string;
};
type Visibility = "visible" | "hidden" | "unknown";
type Observation = { at: number; visibility: Visibility };
type View = { identity: Presentation; ws?: Observation; commit?: Observation; queued?: boolean };
const views = new Map<string, View>();
const viewKey = (jobId: string, snapshotId: string) => jobId + ":" + snapshotId;
const longTasks: PerformanceEntry[] = [];
let longTaskObserver: PerformanceObserver | undefined;
const clickTimes = new WeakMap<RunOperation, number>();

function remember<T>(target: Map<string, T>, key: string, value: T) {
  if (target.size >= capacity && !target.has(key)) target.delete(target.keys().next().value!);
  target.set(key, value);
}

export function trackRunRequest(timingId: string, operation: RunOperation | undefined, request_id: string) {
  if (!operation) return;
  currentAttempt.set(operation, { timing_id: timingId, request_id });
  remember(pending, timingId, { operation, request_id, expires: Date.now() + linkLifetime });
}

export function linkRunJob(timingId: string, jobId: string, response?: { at: number; snapshotId: string }) {
  if (response && uuidFormat.test(response.snapshotId) && (pending.has(timingId) || jobs.has(jobId))) {
    remember(responses, jobId, response);
  }
  const attempt = pending.get(timingId);
  if (!attempt) {
    if (response) reportPresentation(jobId);
    return;
  }
  pending.delete(timingId);
  if (attempt.expires < Date.now()) return;
  remember(jobs, jobId, attempt);
  reportRunTiming(attempt.operation, "link", { request_id: attempt.request_id, job_id: jobId });
  reportPresentation(jobId);
}

function observeLongTasks() {
  if (typeof PerformanceObserver === "undefined"
      || !PerformanceObserver.supportedEntryTypes?.includes("longtask")) return;
  longTaskObserver = new PerformanceObserver(list => keepLongTasks(list.getEntries()));
  longTaskObserver.observe({ type: "longtask", buffered: true });
}

function keepLongTasks(entries: PerformanceEntry[]) {
  for (const entry of entries) {
    if (longTasks.length >= capacity) longTasks.shift();
    longTasks.push(entry);
  }
}

function visibility(): Visibility {
  if (typeof document === "undefined") return "unknown";
  return document.visibilityState === "visible" ? "visible" : "hidden";
}

function observe(identity: Presentation, stage: "ws" | "commit", at: number) {
  if (!pageId || !uuidFormat.test(identity.snapshotId)) return;
  const key = viewKey(identity.jobId, identity.snapshotId);
  const view = views.get(key) ?? { identity };
  if (view.identity.workflowId !== identity.workflowId || view.identity.nodeId !== identity.nodeId
      || view.identity.snapshotId !== identity.snapshotId || view[stage]) return;
  view[stage] = { at, visibility: visibility() };
  remember(views, key, view);
  if (stage === "ws") remember(runningSnapshots, identity.jobId, identity.snapshotId);
  reportPresentation(identity.jobId);
}

export function reportRunningTiming(identity: Presentation, at = performance.now()) {
  observe(identity, "ws", at);
}

export function reportRunningCommit(identity: Presentation, at = performance.now()) {
  observe(identity, "commit", at);
}

function reportPresentation(jobId: string) {
  const attempt = jobs.get(jobId);
  const snapshotId = responses.get(jobId)?.snapshotId ?? runningSnapshots.get(jobId);
  const view = snapshotId && views.get(viewKey(jobId, snapshotId));
  if (!attempt || !view || attempt.expires < Date.now()) return;
  const { identity, ws, commit } = view;
  const { operation } = attempt;
  if (identity.workflowId !== operation.workflow_id || identity.nodeId !== operation.graph_node_id) return;
  const inputAt = clickTimes.get(operation);
  const fields = { request_id: attempt.request_id, job_id: jobId, snapshot_id: identity.snapshotId };
  if (ws && !attempt.runningReported) {
    attempt.runningReported = true;
    reportRunTiming(operation, "running", {
      ...fields, ws_visibility: ws.visibility,
      input_to_ws_running_ms: inputAt === undefined ? undefined : ws.at - inputAt,
    });
  }
  if (!commit || view.queued || attempt.visualReported) return;
  view.queued = true;
  let frame: number | undefined;
  let timer: number | undefined;
  const finish = (frameAt?: number) => {
    if (attempt.visualReported) return;
    attempt.visualReported = true;
    if (frame !== undefined) window.cancelAnimationFrame(frame);
    if (timer !== undefined) window.clearTimeout(timer);
    if (longTaskObserver) keepLongTasks(longTaskObserver.takeRecords());
    const ws = view.ws;
    const tasks = longTasks.filter(task =>
      task.startTime < (frameAt ?? commit.at) && task.startTime + task.duration > (ws?.at ?? commit.at));
    const responseAt = responses.get(jobId)?.at;
    reportRunTiming(operation, "visual", {
      ...fields,
      visual_source: "react_commit",
      ws_visibility: ws?.visibility,
      commit_visibility: commit.visibility,
      frame_visibility: frameAt === undefined ? undefined : visibility(),
      dom_commit_to_frame_ms: frameAt === undefined ? undefined : frameAt - commit.at,
      long_task_max_ms: longTaskObserver ? Math.max(0, ...tasks.map(task => task.duration)) : undefined,
      ws_running_to_dom_ms: ws && commit.at >= ws.at ? commit.at - ws.at : undefined,
      dom_commit_to_ws_ms: ws && commit.at < ws.at ? ws.at - commit.at : undefined,
      rest_response_to_ws_running_ms: responseAt === undefined || !ws ? undefined : ws.at - responseAt,
      rest_response_to_dom_running_ms: responseAt === undefined ? undefined : commit.at - responseAt,
      input_to_ws_running_ms: inputAt === undefined || !ws ? undefined : ws.at - inputAt,
      input_to_dom_running_ms: inputAt === undefined ? undefined : commit.at - inputAt,
    });
  };
  // The committed time survives a missed/throttled frame. Never wait for
  // frames before updating the UI or accepting the run.
  if (commit.visibility === "visible" && typeof window.requestAnimationFrame === "function") {
    frame = window.requestAnimationFrame(() => finish(performance.now()));
    timer = window.setTimeout(() => finish(), 1000);
  } else {
    finish();
  }
}
