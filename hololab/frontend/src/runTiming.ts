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
        window.addEventListener("pagehide", queue.exit);
      }
    }).catch(() => observeUpload("config", 0, 0, 1, 0));
}

export function runTimingEnabled() { return pageId !== undefined; }

export function startRunTiming(workflow_id: string, graph_node_id: string, inputAt: number): RunOperation | undefined {
  // Legacy graph IDs can be arbitrary strings. Skip diagnostics for IDs
  // outside the wire allowlist so they cannot take down a whole batch.
  if (!pageId || !uuidFormat.test(workflow_id) || !nodeFormat.test(graph_node_id)) return;
  const operation = { workflow_id, graph_node_id, page_id: pageId, operation_id: newId() };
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
const jobs = new Map<string, Attempt & { runningReported?: boolean; visualReported?: boolean }>();
const earlyRunning = new Map<string, number>();
type Visual = { wsAt: number; paintAt: number; responseAt?: number };
const earlyVisual = new Map<string, Visual>();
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

export function linkRunJob(timingId: string, jobId: string) {
  const attempt = pending.get(timingId);
  if (!attempt) return;
  pending.delete(timingId);
  if (attempt.expires < Date.now()) return;
  remember(jobs, jobId, attempt);
  reportRunTiming(attempt.operation, "link", { request_id: attempt.request_id, job_id: jobId });
  const running = earlyRunning.get(jobId);
  if (running !== undefined) {
    earlyRunning.delete(jobId);
    reportRunningTiming(jobId, running);
  }
  const visual = earlyVisual.get(jobId);
  if (visual) {
    earlyVisual.delete(jobId);
    reportVisualTiming(jobId, visual);
  }
}

export function reportRunningTiming(jobId: string, wsAt: number) {
  if (!pageId) return;
  const attempt = jobs.get(jobId);
  if (!attempt) {
    if (!earlyRunning.has(jobId)) remember(earlyRunning, jobId, wsAt);
    return;
  }
  if (attempt.runningReported || attempt.expires < Date.now()) return;
  attempt.runningReported = true;
  const inputAt = clickTimes.get(attempt.operation);
  reportRunTiming(attempt.operation, "running", {
    request_id: attempt.request_id, job_id: jobId,
    input_to_ws_running_ms: inputAt === undefined ? undefined : wsAt - inputAt,
  });
}

export function reportVisualTiming(jobId: string, visual: Visual) {
  if (!pageId) return;
  const attempt = jobs.get(jobId);
  if (!attempt) {
    remember(earlyVisual, jobId, visual);
    return;
  }
  if (!attempt.visualReported && attempt.expires >= Date.now()) {
    attempt.visualReported = true;
    const { wsAt, paintAt, responseAt } = visual;
    const started = clickTimes.get(attempt.operation);
    reportRunTiming(attempt.operation, "visual", {
      request_id: attempt.request_id, job_id: jobId,
      ws_running_to_dom_ms: paintAt - wsAt,
      rest_response_to_ws_running_ms: responseAt === undefined ? undefined : wsAt - responseAt,
      rest_response_to_dom_running_ms: responseAt === undefined ? undefined : paintAt - responseAt,
      input_to_ws_running_ms: started === undefined ? undefined : wsAt - started,
      input_to_dom_running_ms: started === undefined ? undefined : paintAt - started,
    });
  }
}
