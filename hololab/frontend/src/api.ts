import { linkRunJob, reportRunTiming, runTimingEnabled, trackRunRequest, type RunOperation } from "./runTiming";
import { beginRunDispatch } from "./runPriority";
import { readExactJSON } from "./exactIntegers";
import { preparationBlockerText, scopeNodePreparation } from "./canvas/parameterReadiness";
import type { EnvironmentReport } from "./canvas/EnvironmentChecks";
// Thin REST client. All calls are same-origin — in dev, Vite proxies /api and
// /proxy to the gateway on :8828 (see vite.config.ts).
//
// Every helper here routes through ``resilientFetch`` — that layer retries
// transient network / 5xx failures on idempotent methods so a brief gateway
// restart no longer leaves cards in a permanent error state. ``json<T>``
// still turns 4xx business errors into ``ApiError`` unchanged. See ``net.ts``.

import { pLimitPriority, resilientFetch } from "./net";
import {
  getActiveHandlePriority,
  PREVIEW_USER_PRIORITY,
  subscribeHandlePriorityChanges,
} from "./canvas/previewLoadOrder";
import { newId } from "./newId";
import {editWorkflowFile} from './canvas/editWorkflowFile';
import {diffDocument} from './canvas/workflowPatch';
import type {
  CatalogPack,
  ComputeNode,
  HandleInfo,
  HandleSummary,
  JobDetail,
  LogTail,
  NodeEffectiveConfig,
  NodeMetrics,
  RunSummaryRow,
  SnapshotDeleteResult,
  SnapshotDeletionPreview,
  SnapshotDetail,
  WorkflowGraph,
} from "./wire";

async function json<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let detail: unknown = res.statusText;
    try {
      detail = await res.json();
    } catch {
      /* ignore body-parse errors */
    }
    throw new ApiError(res.status, detail);
  }
  return readExactJSON<T>(res);
}

export class ApiError extends Error {
  status: number;
  detail: unknown;
  constructor(status: number, detail: unknown) {
    // FastAPI wraps HTTPException detail in {"detail": "..."}. Surface it
    // as the error message so callers using err.message get human-readable
    // text instead of the bare "HTTP 400" / "HTTP 500" status string.
    let msg: string;
    if (typeof detail === "string") {
      msg = detail;
    } else if (
      detail !== null &&
      typeof detail === "object" &&
      "detail" in (detail as object) &&
      typeof (detail as Record<string, unknown>).detail === "string"
    ) {
      msg = (detail as Record<string, unknown>).detail as string;
    } else {
      msg = `HTTP ${status}`;
    }
    super(msg);
    this.status = status;
    this.detail = detail;
  }
}

// -- catalog / online state --------------------------------------------------

export const getPackCatalog = () =>
  resilientFetch("/api/pack-catalog").then(json<CatalogPack[]>);

export type WorkflowViewerView = Record<string, unknown>;

export const getWorkflowViewerView = (workflowId: string) =>
  resilientFetch(`/api/workflows/${encodeURIComponent(workflowId)}/viewer-view`).then(
    json<{ workflow_id: string; view: WorkflowViewerView | null }>,
  );

export const putWorkflowViewerView = (workflowId: string, view: WorkflowViewerView | null) =>
  resilientFetch(`/api/workflows/${encodeURIComponent(workflowId)}/viewer-view`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ view }),
  }).then(json<{ workflow_id: string; view: WorkflowViewerView | null; updated_ts: number }>);

export const getComputeNodes = () =>
  resilientFetch("/api/nodes").then(json<ComputeNode[]>);

// Rolling per-node CPU / mem / GPU history for the pulse panel. ``since``
// (seconds since epoch) narrows the reply to samples newer than the
// cutoff — useful after a WS reconnect to avoid re-downloading the full
// hour when the browser only needs the last few seconds.
export interface MetricsHistoryResponse {
  sample_interval_s: number;
  nodes: Record<string, NodeMetrics[]>;
}

export const getMetricsHistory = (since?: number) => {
  const qs = since !== undefined ? `?since=${encodeURIComponent(String(since))}` : "";
  return resilientFetch(`/api/nodes/metrics/history${qs}`).then(
    json<MetricsHistoryResponse>,
  );
};

export const getRecentJobs = () =>
  resilientFetch("/api/jobs?include_cases=false").then(json<Array<Record<string, unknown>>>);

export const listJobs = (opts?: {
  workflowId?: string;
  caseId?: string;
  includeCases?: boolean;
  state?: string;
  limit?: number;
}) => {
  const p = new URLSearchParams();
  if (opts?.workflowId) p.set("workflow_id", opts.workflowId);
  if (opts?.caseId !== undefined) p.set("case_id", opts.caseId);
  if (opts?.includeCases !== undefined) p.set("include_cases", String(opts.includeCases));
  if (opts?.state) p.set("state", opts.state);
  if (opts?.limit !== undefined) p.set("limit", String(opts.limit));
  const qs = p.toString();
  return resilientFetch(`/api/jobs${qs ? `?${qs}` : ""}`).then(
    json<import("./wire").JobSummary[]>,
  );
};

// Job detail — used by the log viewer to enrich the RecentJobRow with the
// bigger ``fail_message`` blob (the panel row only carries ``fail_reason``).
export const getJob = (job_id: string) =>
  resilientFetch(`/api/jobs/${encodeURIComponent(job_id)}`).then(json<JobDetail>);

// Tail persisted stdout / stderr for one job. Default tail is high (10k)
// because most jobs write far less than that and the endpoint pulls one
// SQLite range scan either way — cheaper than paging.
export const tailJobLog = (
  job_id: string,
  opts?: { tail?: number; stream?: "stdout" | "stderr" | "both" },
) => {
  const p = new URLSearchParams();
  if (opts?.tail !== undefined) p.set("tail", String(opts.tail));
  if (opts?.stream) p.set("stream", opts.stream);
  const qs = p.toString();
  return resilientFetch(
    `/api/jobs/${encodeURIComponent(job_id)}/log${qs ? "?" + qs : ""}`,
  ).then(json<LogTail>);
};

// Cancel a live job. Idempotent — returns the current state even when
// the job is already terminal (``already_terminal: true``). For a
// fan-out parent the server cascades to every live shard and lists
// their ids in ``cascaded``.
export interface CancelJobResult {
  job_id: string;
  state: string;
  already_terminal: boolean;
  cascaded: string[];
}

export const cancelJob = (job_id: string) =>
  resilientFetch(`/api/jobs/${encodeURIComponent(job_id)}/cancel`, {
    method: "POST",
  }).then(json<CancelJobResult>);

export interface CancelBatchResult {
  cancelled: string[];
  count: number;
}

export const cancelSnapshotJobs = (snapshot_id: string) =>
  resilientFetch(
    `/api/snapshots/${encodeURIComponent(snapshot_id)}/cancel-jobs`,
    { method: "POST" },
  ).then(json<CancelBatchResult>);

export const cancelNodeJobs = (node_id: string) =>
  resilientFetch(
    `/api/nodes/${encodeURIComponent(node_id)}/cancel-jobs`,
    { method: "POST" },
  ).then(json<CancelBatchResult>);

export const cancelAllJobs = () =>
  resilientFetch(`/api/jobs/cancel-all`, { method: "POST" }).then(
    json<CancelBatchResult>,
  );

// Cold-start hydration walks up to 8 snapshots and can produce ~1000
// unique ``getHandle`` targets (parents + per-shard). Firing them all
// via ``Promise.all`` overflows Chrome's per-renderer pending-request
// quota (``net::ERR_INSUFFICIENT_RESOURCES``), whereupon ``resilient
// Fetch`` retries every failure 6x with exponential backoff and the
// storm balloons to 4-5x its original size. Cap in-flight fetches
// to a value below Chrome's ceiling; 8 lets us saturate the network
// without tripping the resource throttle. See ``net.pLimit``.
//
// Per-id in-flight dedup + session cache absorb the natural
// duplication that comes from walking N snapshots that share most of
// their handle set — the same handle_id shouldn't cost 8 fetches.
// HandleInfo/HandleSummary are stable per id (a handle's proxy_url,
// tags, dim_labels are frozen at emit time), so a resolved response
// is reusable for the lifetime of the tab.
// Facts are the only handle request on the first-paint path.  Full handle
// records unlock file previews and are intentionally kept in their own small
// queue, so opening several persisted drawers cannot occupy connections needed
// by canvas-state/facts.
const PREVIEW_METADATA_CONCURRENCY = 2;
const PREVIEW_SUMMARY_CONCURRENCY = 2;
// A metadata lookup must not leave an expanded drawer undecidable forever.
// Payload streaming uses /proxy and deliberately has no such short timeout.
const HANDLE_FETCH_TIMEOUT_MS = 15_000;
const _handleInfoCache = new Map<string, Promise<HandleInfo>>();
const _handleSummaryCache = new Map<string, Promise<HandleSummary>>();

const _fetchHandleLimited = pLimitPriority(PREVIEW_METADATA_CONCURRENCY, (handle_id: string) =>
  resilientFetch(`/api/handles/${handle_id}`, { cache: "no-store", signal: AbortSignal.timeout(HANDLE_FETCH_TIMEOUT_MS) }).then(json<HandleInfo>),
);
const _fetchHandleSummaryLimited = pLimitPriority(
  PREVIEW_SUMMARY_CONCURRENCY,
  (handle_id: string) =>
    resilientFetch(`/api/handles/${handle_id}/summary`, { cache: "no-store" }).then(json<HandleSummary>),
);

subscribeHandlePriorityChanges(() => {
  _fetchHandleLimited.reprioritize((handle_id) =>
    getActiveHandlePriority(handle_id, PREVIEW_USER_PRIORITY),
  );
  _fetchHandleSummaryLimited.reprioritize((handle_id) =>
    getActiveHandlePriority(handle_id, PREVIEW_USER_PRIORITY),
  );
});

export function invalidateTypeMetadata(): void {
  _handleInfoCache.clear();
  _handleSummaryCache.clear();
}

/** Drop cached metadata before an operator explicitly refreshes a preview. */
export const invalidateHandleCache = (handle_id: string) => {
  _handleInfoCache.delete(handle_id);
  _handleSummaryCache.delete(handle_id);
};

export const getHandle = (
  handle_id: string,
  force = false,
  priority?: number,
): Promise<HandleInfo> => {
  if (force) invalidateHandleCache(handle_id);
  const hit = _handleInfoCache.get(handle_id);
  if (hit) return hit;
  const effectivePriority =
    priority ?? (force ? PREVIEW_USER_PRIORITY : getActiveHandlePriority(handle_id, PREVIEW_USER_PRIORITY));
  const p = _fetchHandleLimited.withPriority(effectivePriority, handle_id).catch((err) => {
    _handleInfoCache.delete(handle_id);
    throw err;
  });
  _handleInfoCache.set(handle_id, p);
  return p;
};

export const getHandleSummary = (
  handle_id: string,
  force = false,
  priority?: number,
): Promise<HandleSummary> => {
  if (force) _handleSummaryCache.delete(handle_id);
  const hit = _handleSummaryCache.get(handle_id);
  if (hit) return hit;
  const effectivePriority =
    priority ?? (force ? PREVIEW_USER_PRIORITY : getActiveHandlePriority(handle_id, PREVIEW_USER_PRIORITY));
  const p = _fetchHandleSummaryLimited.withPriority(effectivePriority, handle_id).catch((err) => {
    _handleSummaryCache.delete(handle_id);
    throw err;
  });
  _handleSummaryCache.set(handle_id, p);
  return p;
};

/** Compact, batched display evidence for the first canvas paint.  ``pending``
 * is an expected state while the gateway's post-completion probe is running;
 * callers must not substitute guessed dimensions for it. */
export interface HandleFacts {
  handle_id: string;
  status: "pending" | "ready" | "failed";
  dim_labels?: string[];
  tags?: string[];
  facts?: Record<string, unknown>;
  schema_version?: number;
  error?: string | null;
}

export const getHandleFacts = (handle_ids: string[]) =>
  resilientFetch("/api/handles/facts", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ handle_ids }),
  }).then(json<{ facts: HandleFacts[] }>);

// -- workflows ---------------------------------------------------------------

// Last-run summary attached to each Gallery row so the card can render
// its state pip + timestamp without a follow-up round trip.
export interface WorkflowLastRun {
  snapshot_id: string;
  created_ts: number;
  state: string;
  state_counts: Record<string, number>;
  job_count: number;
}

export interface WorkflowSummary {
  id?: string | null;
  path?: string | null;
  missing?: boolean;
  workflow_id: string;
  name: string;
  node_count: number;
  created_ts: number;
  updated_ts: number;
  last_run: WorkflowLastRun | null;
}

export const listWorkflows = () =>
  resilientFetch("/api/workflows").then(json<WorkflowSummary[]>);

export const moveWorkflowFile = (
  workflowId: string,
  body: { parent_dir: string; name?: string },
) =>
  resilientFetch(`/api/workflows/${encodeURIComponent(workflowId)}/move`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  }).then(json<{ id: string; path: string; rev: number }>);

interface WorkflowDetail {
  workflow_id: string;
  name: string;
  graph: WorkflowGraph;
  path: string | null;
  missing: boolean;
  saving?: boolean;
  rev: number;
  created_ts: number;
  updated_ts: number;
}

export const getWorkflow = (id: string) =>
  resilientFetch(`/api/workflows/${encodeURIComponent(id)}`).then(json<WorkflowDetail>);

export const workflowDraftUrl = (id: string) =>
  `/api/workflows/${encodeURIComponent(id)}?canvas=true`;

export const getWorkflowDraft = (id: string, signal?: AbortSignal) =>
  resilientFetch(workflowDraftUrl(id), { signal }).then(json<WorkflowDetail>);

export const getCanvasState = (workflow_id: string) =>
  resilientFetch(`/api/workflows/${workflow_id}/canvas-state`).then(
    json<import("./canvas/executionAnalysis").ExecutionAnalysis>,
  );

export const saveWorkflow = (body: {
  workflow_id?: string;
  name: string;
  graph: WorkflowGraph;
  // Optimistic-lock guard: the ``updated_ts`` the caller last saw. When
  // present, the gateway rejects the save with 409 if the persisted row
  // has moved past it (see ``WorkflowConflict`` server-side). Omit for
  // brand-new drafts (no row yet).
  base_updated_ts?: number;
  // Intentional unconditional write — skips the CAS. Reserved for
  // trusted callers that mean to clobber (e.g. restore-from-snapshot).
  // Browser clients should NOT send this; the app relies on the 428
  // Precondition Required response to stop stale-bundle clobbers.
  overwrite?: boolean;
  // Opaque per-tab id. Echoed on the ``workflow_updated`` broadcast so
  // the initiating tab ignores the round-trip of its own edit.
  origin?: string;
}, signal?: AbortSignal) =>
  resilientFetch("/api/workflows", {
    method: "POST",
    signal,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  }).then(json<{ workflow_id: string; name: string; updated_ts: number }>);

// Body shape the gateway returns inside a 409 ``ApiError.detail``. Surfaced
// through ``useDraftAutosave`` so the UI can pop a resolve-conflict dialog.
export interface WorkflowConflictDetail {
  file_changes?: Record<string, unknown> | null;
  code: "workflow_conflict";
  message: string;
  base_updated_ts: number;
  current: {
    workflow_id: string;
    name: string;
    graph: WorkflowGraph;
    created_ts: number;
    updated_ts: number;
  };
}

export function isWorkflowConflict(
  err: unknown,
): err is ApiError & { detail: WorkflowConflictDetail } {
  if (!(err instanceof ApiError)) return false;
  if (err.status !== 409) return false;
  const raw = err.detail as { code?: unknown; detail?: unknown } | null;
  const d = (raw?.code ? raw : raw?.detail) as {code?: unknown} | null;
  if (!d || typeof d !== "object" || d.code !== "workflow_conflict") return false;
  err.detail = d; // FastAPI wraps HTTPException payloads in {detail: ...}.
  return true;
}

// Body shape the gateway returns inside a 428 ``ApiError.detail``. Fires
// when a save on an existing workflow arrives without ``base_updated_ts``
// (stale-bundle Chrome tab, unaware script). Surfaced through
// ``useDraftAutosave`` so the UI can park autosave and prompt reload
// instead of silently clobbering.
export interface WorkflowPreconditionRequiredDetail {
  code: "workflow_precondition_required";
  message: string;
  current: {
    workflow_id: string;
    name: string;
    graph: WorkflowGraph;
    created_ts: number;
    updated_ts: number;
  };
}

export function isWorkflowPreconditionRequired(
  err: unknown,
): err is ApiError & { detail: WorkflowPreconditionRequiredDetail } {
  if (!(err instanceof ApiError)) return false;
  if (err.status !== 428) return false;
  const raw = err.detail as { code?: unknown; detail?: unknown } | null;
  const d = (raw?.code ? raw : raw?.detail) as {code?: unknown} | null;
  if (!d || typeof d !== "object" || d.code !== "workflow_precondition_required") return false;
  err.detail = d;
  return true;
}

export const deleteWorkflow = (workflow_id: string) =>
  resilientFetch(`/api/workflows/${workflow_id}`, { method: "DELETE" }).then(
    json<{ workflow_id: string; state: string }>,
  );

type Preparation = {
  token: string;
  run_blockers?: string[];
  issues?: {node_id?: string; message: string}[];
  environment_checks?: Record<string, EnvironmentReport>;
};
const preparationCache = new Map<string, Preparation>();
// Hover and click frequently overlap.  One strict prepare can include a
// seconds-long node-side identity check, so never start a second equivalent
// RPC while the first is still resolving.
const preparationInFlight = new Map<string, Promise<Preparation>>();
const preparationEpochByWorkflow = new Map<string, number>();
// A preparation token is bound to the complete graph revision, not merely a
// workflow/node pair.  Callers that explicitly prepare a supplied graph keep
// that graph in the key; the normal UI path prepares the persisted draft.
const preparationKey = (workflowId: string, nodeId?: string, graph?: WorkflowGraph) =>
  `${workflowId}:${nodeId ?? "*"}:${graph ? JSON.stringify(graph) : "draft"}`;

/** Discard revision-bound tokens after a successful draft write. */
export function invalidateWorkflowPreparations(workflowId: string): void {
  preparationEpochByWorkflow.set(workflowId, (preparationEpochByWorkflow.get(workflowId) ?? 0) + 1);
  const prefix = `${workflowId}:`;
  for (const key of preparationCache.keys()) if (key.startsWith(prefix)) preparationCache.delete(key);
  // An old hover RPC cannot be cancelled reliably; remove its single-flight
  // slot so the post-save request creates a token for the new revision.
  for (const key of preparationInFlight.keys()) if (key.startsWith(prefix)) preparationInFlight.delete(key);
}

const preparationEvidence = new WeakMap<Preparation, {id: string; timings: Record<string, number>}>();

function gatewayResponseTiming(response: Response): number | undefined {
  const duration = response.headers.get("Server-Timing")
    ?.match(/(?:^|,)\s*gateway(?:_total)?\s*;\s*dur=(\d+(?:\.\d+)?)(?=\s*(?:[,;]|$))/i)?.[1];
  if (duration === undefined) return;
  const value = Number(duration);
  return Number.isFinite(value) ? value : undefined;
}

// The Case API acknowledges admission with 202; the later job link comes by WS.
export async function submitTimedCaseNode<T>(
  url: string,
  body: {
    batch_id: string;
    case_revision: string | number;
    reuse_pinned_head_if_unchanged?: boolean;
    inherit_unrun_identities_from_version_id?: string;
    preserve_unrun_sibling_identities?: boolean;
    allow_drop_pinned_identities?: boolean;
  },
  operation: RunOperation | undefined,
): Promise<T> {
  const timingId = operation ? newId() : undefined;
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (timingId) {
    url += `?hl_timing=${timingId}`;
    headers["X-HoloLab-Timing-ID"] = timingId;
    headers["X-HoloLab-Run-Timing"] = "1";
    headers["X-HoloLab-Case-Batch"] = body.batch_id;
    trackRunRequest(timingId, operation, body.batch_id);
  }
  const takeResource = operation ? watchRunResource(url) : undefined;
  const started = performance.now();
  let outcome = "unknown";
  let gatewayMs: number | undefined;
  const endRunPriority = beginRunDispatch();
  try {
    const response = await fetch(url, {
      method: "POST",
      headers,
      body: JSON.stringify(body),
      priority: "high",
    } as RequestInit);
    outcome = response.ok ? "accepted" : "error";
    if (operation) gatewayMs = gatewayResponseTiming(response);
    return await json<T>(response);
  } finally {
    endRunPriority();
    if (operation) {
      const finished = performance.now();
      const resource = runResourceTiming(url, finished, takeResource?.());
      reportRunTiming(operation, "attempt", {
        request_id: body.batch_id, timing_id: timingId, outcome,
        dispatch_request_ms: finished - started, gateway_ms: gatewayMs ?? resource?.gatewayMs,
        ...resource?.network,
      });
    }
  }
}

const watchedRunResources = new Map<string, PerformanceResourceTiming | undefined>();
let runResourceObserver: PerformanceObserver | undefined;

function rememberRunResources(entries: PerformanceEntry[]) {
  for (const entry of entries) {
    if (entry.entryType === "resource" && watchedRunResources.has(entry.name)) {
      watchedRunResources.set(entry.name, entry as PerformanceResourceTiming);
    }
  }
}

function watchRunResource(url: string): (() => PerformanceResourceTiming | undefined) | undefined {
  if (typeof window === "undefined" || typeof PerformanceObserver === "undefined"
      || !PerformanceObserver.supportedEntryTypes?.includes("resource")
      || watchedRunResources.size >= 32) return;
  const name = new URL(url, window.location.origin).href;
  if (!runResourceObserver) {
    runResourceObserver = new PerformanceObserver(list => rememberRunResources(list.getEntries()));
    runResourceObserver.observe({ type: "resource" });
  }
  watchedRunResources.set(name, undefined);
  return () => {
    if (!runResourceObserver || !watchedRunResources.has(name)) return;
    rememberRunResources(runResourceObserver.takeRecords());
    const entry = watchedRunResources.get(name);
    watchedRunResources.delete(name);
    if (watchedRunResources.size === 0) {
      runResourceObserver.disconnect();
      runResourceObserver = undefined;
    }
    return entry;
  };
}

function runResourceTiming(
  url: string, completedAt: number, observed?: PerformanceResourceTiming,
) {
  if (typeof window === "undefined" || !window.location) return;
  const name = new URL(url, window.location.origin).href;
  const entry = observed ?? performance.getEntriesByName(name, "resource").at(-1) as PerformanceResourceTiming | undefined;
  if (!entry?.requestStart || !entry.responseStart) return;
  const elapsed = (end: number, start: number) => Math.max(0, end - start);
  const network: Record<string, number> = {
    queueing_ms: elapsed(entry.requestStart, entry.fetchStart),
    waiting_ttfb_ms: elapsed(entry.responseStart, entry.requestStart),
    download_ms: elapsed(entry.responseEnd, entry.responseStart),
    response_end_to_client_ms: elapsed(completedAt, entry.responseEnd),
  };
  if (entry.domainLookupStart > 0 && entry.connectStart > 0) {
    network.before_dns_ms = elapsed(entry.domainLookupStart, entry.fetchStart);
    network.dns_ms = elapsed(entry.domainLookupEnd, entry.domainLookupStart);
    network.dns_to_connect_ms = elapsed(entry.connectStart, entry.domainLookupEnd);
    network.connect_ms = elapsed(entry.connectEnd, entry.connectStart);
    network.connect_to_request_ms = elapsed(entry.requestStart, entry.connectEnd);
    if (entry.secureConnectionStart > 0) {
      network.tls_ms = elapsed(entry.connectEnd, entry.secureConnectionStart);
    }
  }
  return { network, gatewayMs: entry.serverTiming?.find(item => item.name === "gateway" || item.name === "gateway_total")?.duration };
}

function requestPreparation(workflowId: string, nodeId?: string, graph?: WorkflowGraph) {
  const prepareId = nodeId && runTimingEnabled() ? newId() : undefined;
  const path = `/api/workflows/${workflowId}/prepare`;
  const url = prepareId ? `${path}?hl_timing=${prepareId}` : path;
  const started = performance.now();
  let gatewayMs: number | undefined;
  const takeResource = prepareId ? watchRunResource(url) : undefined;
  return resilientFetch(url, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(nodeId ? { "X-HoloLab-Preparation-Response": "dispatch" } : {}),
      ...(prepareId ? { "X-HoloLab-Timing-ID": prepareId } : {}),
    },
    body: preparationBody(nodeId, graph),
  }).then(response => {
    if (prepareId) gatewayMs = gatewayResponseTiming(response);
    return json<Preparation>(response);
  }).then(result => {
    const prepared = scopeNodePreparation(result, nodeId);
    if (prepareId) {
      const finished = performance.now();
      const resource = runResourceTiming(url, finished, takeResource?.());
      const timings: Record<string, number> = { prepare_fetch_ms: finished - started };
      for (const [key, value] of Object.entries(resource?.network ?? {})) {
        timings[`prepare_${key}`] = value;
      }
      const prepareGatewayMs = gatewayMs ?? resource?.gatewayMs;
      if (prepareGatewayMs !== undefined) timings.prepare_gateway_ms = prepareGatewayMs;
      preparationEvidence.set(prepared, {id: prepareId, timings});
    }
    return prepared;
  }).finally(() => { takeResource?.(); });
}

function preparationBody(nodeId?: string, graph?: WorkflowGraph): string {
  return JSON.stringify({
    ...(nodeId ? { node_id: nodeId } : {}),
    ...(graph ? { graph } : {}),
  });
}

/** Warm the strict, revision-bound preflight while the operator approaches Run. */
export async function warmNodePreparation(
  workflowId: string,
  nodeId: string,
  graph?: WorkflowGraph,
): Promise<void> {
  const key = preparationKey(workflowId, nodeId, graph);
  const epoch = preparationEpochByWorkflow.get(workflowId) ?? 0;
  if (preparationCache.has(key)) return;
  let pending = preparationInFlight.get(key);
  if (!pending) {
    pending = requestPreparation(workflowId, nodeId, graph);
    preparationInFlight.set(key, pending);
    void pending.finally(() => {
      if (preparationInFlight.get(key) === pending) preparationInFlight.delete(key);
    }).catch(() => {});
  }
  const prepared = await pending;
  if (!prepared.run_blockers?.length && (preparationEpochByWorkflow.get(workflowId) ?? 0) === epoch) {
    preparationCache.set(key, prepared);
  }
}

type PreparationHeaders = {
  headers: Record<string, string>;
  elapsedMs: number;
  source: "cold" | "warm" | "inflight";
  evidence?: {id: string; timings: Record<string, number>};
};

async function preparationHeaders(
  workflowId: string,
  nodeId?: string,
  graph?: WorkflowGraph,
): Promise<PreparationHeaders> {
  const started = performance.now();
  const key = preparationKey(workflowId, nodeId, graph);
  const cached = preparationCache.get(key);
  if (cached) {
    preparationCache.delete(key); // never reuse a warm token after a submission attempt
    return {
      headers: { "X-Preparation-Token": cached.token, "X-Request-ID": newId() },
      elapsedMs: performance.now() - started,
      source: "warm", evidence: preparationEvidence.get(cached),
    };
  }
  // A click may arrive while a hover preflight is still running. Consume its
  // result rather than dispatching the same strict environment/identity RPC.
  const inflight = preparationInFlight.get(key);
  if (inflight) {
    const prepared = await inflight;
    if (prepared.run_blockers?.length) throw new Error(preparationBlockerText(prepared));
    return {
      headers: { "X-Preparation-Token": prepared.token, "X-Request-ID": newId() },
      elapsedMs: performance.now() - started,
      source: "inflight", evidence: preparationEvidence.get(prepared),
    };
  }
  const prepared = await requestPreparation(workflowId, nodeId, graph);
  if (prepared.run_blockers?.length) throw new Error(preparationBlockerText(prepared));
  return {
    headers: { "X-Preparation-Token": prepared.token, "X-Request-ID": newId() },
    elapsedMs: performance.now() - started,
    source: "cold", evidence: preparationEvidence.get(prepared),
  };
}

export const runWorkflow = async (workflow_id: string) => {
  const {headers} = await preparationHeaders(workflow_id);
  return resilientFetch(`/api/workflows/${workflow_id}/run`, { method: "POST", headers }, { retryNonIdempotent: true }).then(
    json<{ workflow_id: string; snapshot_id: string | null; node_count: number }>,
  );
};

// -- run history --------------------------------------------------------------

export const listWorkflowRuns = (
  workflow_id: string,
  includeCases = false,
  caseId?: string,
) => {
  const p = new URLSearchParams();
  if (includeCases) p.set("include_cases", "true");
  if (caseId !== undefined) p.set("case_id", caseId);
  const qs = p.toString();
  return resilientFetch(`/api/workflows/${workflow_id}/runs${qs ? `?${qs}` : ""}`).then(
    json<RunSummaryRow[]>,
  );
};

export const patchRun = (
  workflow_id: string,
  snapshot_id: string,
  patch: { favorite?: boolean; note?: string | null },
) =>
  resilientFetch(`/api/workflows/${workflow_id}/runs/${snapshot_id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  }).then(json<{ snapshot_id: string; favorite: boolean; note: string | null }>);

export const getSnapshot = (snapshot_id: string) =>
  resilientFetch(`/api/snapshots/${snapshot_id}`).then(json<SnapshotDetail>);

// Read-only preview: how a would-be snapshot-delete would resolve
// under the ref-counting rule (kept vs removed artifacts, freed bytes,
// blocking live jobs). Powers the confirm modal on Run History's
// right-click "delete run + artifacts" menu.
export const previewSnapshotDeletion = (snapshot_id: string) =>
  resilientFetch(`/api/snapshots/${snapshot_id}/deletion-preview`).then(
    json<SnapshotDeletionPreview>,
  );

// Fire the delete. Idempotent: unknown snapshot returns
// ``{state: "gone"}``. Refuses with 409 if any attributed job is still
// non-terminal (pending / assigned / running) — the caller should
// surface the ``live_jobs`` list from the error detail and suggest
// cancelling the run first.
export const deleteSnapshot = (snapshot_id: string) =>
  resilientFetch(`/api/snapshots/${snapshot_id}`, { method: "DELETE" }).then(
    json<SnapshotDeleteResult>,
  );

export const restoreFromSnapshot = async (workflow_id: string, snapshot_id: string) => {
  const [current,snapshot]=await Promise.all([getWorkflow(workflow_id),getSnapshot(snapshot_id)]);
  if(snapshot.workflow_id!==workflow_id)throw Error('snapshot belongs to a different workflow');
  const ops=diffDocument(current,{name:current.name,graph:snapshot.graph});
  if(ops.length)await editWorkflowFile(workflow_id,current.rev,ops);
};

export const rerunFromNode = (snapshot_id: string, graph_node_id: string) =>
  resilientFetch(
    `/api/snapshots/${snapshot_id}/rerun-from/${encodeURIComponent(graph_node_id)}`,
    { method: "POST", headers: { "X-Request-ID": newId() } },
    { retryNonIdempotent: true },
  ).then(
    json<{
      workflow_id: string;
      original_snapshot_id: string;
      new_snapshot_id: string;
      rerun_from_graph_node_id: string;
      rerun_graph_node_ids: string[];
      reused_graph_node_ids: string[];
      reused_job_ids: string[];
    }>,
  );

// Cosmetic patch — updates the draft's ``preview_open`` (and future
// cosmetic fields) on one graph node, mirroring to the workflow's
// latest snapshot so switching to the "last run" view preserves the
// drawer state. Structural fields (params, edges, assigned_node_id)
// cannot be patched through this endpoint — see the classification
// table in docs/workflow-schema.md.
export const patchWorkflowGraphNodeCosmetic = (
  workflow_id: string,
  graph_node_id: string,
  patch: { preview_open?: string | null; position?: { x: number; y: number }; comment?: string | null },
) =>
  resilientFetch(
    `/api/workflows/${workflow_id}/graph-nodes/${encodeURIComponent(graph_node_id)}/cosmetic`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    },
  ).then(
    json<{
      workflow_id: string;
      graph_node_id: string;
      applied: Record<string, unknown>;
      mirrored_to: string | null;
    }>,
  );

// Same idea as the workflow-side patch but for a specific snapshot's
// graph_json. Structurally immutable, cosmetically mutable — see
// docs/workflow-schema.md.
export const patchSnapshotGraphNodeCosmetic = (
  snapshot_id: string,
  graph_node_id: string,
  patch: { preview_open?: string | null; position?: { x: number; y: number }; comment?: string | null },
) =>
  resilientFetch(
    `/api/snapshots/${snapshot_id}/graph-nodes/${encodeURIComponent(graph_node_id)}/cosmetic`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    },
  ).then(
    json<{
      snapshot_id: string;
      graph_node_id: string;
      applied: Record<string, unknown>;
    }>,
  );

// V8 Continue/Fork model: dispatch one graph node against a base
// snapshot. The endpoint decides Continue (extend the base) vs Fork
// (create a child snapshot) based on whether the target node already
// has an artifact in the base. ``base_snapshot_id`` defaults to the
// workflow's most recent snapshot when omitted.
export const dispatchNode = async (
  workflow_id: string,
  graph_node_id: string,
  opts?: { base_snapshot_id?: string; graph?: WorkflowGraph; timing?: RunOperation },
) => {
  let dispatchRequestMs = 0;
  let dispatchNetwork: Record<string, number> | undefined;
  const submit = async (prepared: PreparationHeaders) => {
    const headers = prepared.headers;
    const requestId = headers["X-Request-ID"];
    const timingId = newId();
    const query = new URLSearchParams({ hl_timing: timingId });
    if (opts?.base_snapshot_id) query.set("base_snapshot_id", opts.base_snapshot_id);
    const dispatchUrl = `/api/workflows/${workflow_id}/dispatch/${encodeURIComponent(graph_node_id)}?${query}`;
    trackRunRequest(timingId, opts?.timing, requestId);
    const takeResource = opts?.timing ? watchRunResource(dispatchUrl) : undefined;
    const started = performance.now();
    let outcome = "unknown";
    let jobId: string | undefined;
    let gatewayMs: number | undefined;
    dispatchNetwork = undefined;
    try {
      const result = await resilientFetch(
        dispatchUrl,
        { method: "POST", headers: { ...headers, "X-HoloLab-Timing-ID": timingId,
          ...(opts?.timing ? { "X-HoloLab-Run-Timing": "1" } : {}) } },
        // A lost response may already have queued a fan-out parent. Never
        // replay this POST automatically while its durable claim is pending.
        { retryNonIdempotent: false },
      ).then(response => {
        if (opts?.timing) gatewayMs = gatewayResponseTiming(response);
        return json<{
            snapshot_id: string;
            job_id: string;
            state: string;
            graph_node_id: string;
            algorithm_name: string;
            algorithm_version: string;
            operation: "continue" | "fork";
            parent_snapshot_id?: string;
            forked_at?: string;
          }>(response);
      });
      jobId = result.job_id;
      outcome = "accepted";
      linkRunJob(timingId, result.job_id, { at: performance.now(), snapshotId: result.snapshot_id });
      return result;
    } catch (error) {
      if (error instanceof ApiError) {
        outcome = error.status === 409 && /preparation\s+is\s+stale/i.test(error.message)
          ? "stale" : "error";
      }
      throw error;
    } finally {
      const elapsed = performance.now() - started;
      dispatchRequestMs += elapsed;
      const resource = runResourceTiming(dispatchUrl, started + elapsed, takeResource?.());
      dispatchNetwork = resource?.network;
      reportRunTiming(opts?.timing, "attempt", {
        request_id: requestId, timing_id: timingId, prepare_id: prepared.evidence?.id, job_id: jobId,
        prepare_source: prepared.source, preparation_ms: prepared.elapsedMs,
        dispatch_request_ms: elapsed, gateway_ms: gatewayMs ?? resource?.gatewayMs, outcome,
        ...prepared.evidence?.timings, ...dispatchNetwork,
      });
    }
  };
  let preparationMs = 0;
  let preparationAttempts = 0;
  const headers = async (graph: WorkflowGraph | undefined) => {
    const prepared = await preparationHeaders(workflow_id, graph_node_id, graph);
    preparationMs += prepared.elapsedMs;
    preparationAttempts += 1;
    return prepared;
  };
  try {
    const result = await submit(await headers(opts?.graph));
    return {
      ...result,
      client_timing: {
        preparation_ms: preparationMs,
        preparation_attempts: preparationAttempts,
        dispatch_request_ms: dispatchRequestMs,
        dispatch_network: dispatchNetwork,
        stale_retry: false,
      },
    };
  } catch (err) {
    // A prepared graph can become stale while an autosave is queued. Refresh
    // exactly once from the persisted server draft, rather than repeating the
    // caller's already-stale graph. The server remains the authority on the
    // revision comparison.
    // 409 is also the gateway's normal "this node already has an active
    // job" response.  Retrying that response submits a second dispatch after
    // the first one has already won, which both obscures the useful job id and
    // makes the card show a spurious failure.  Only retry the precise stale
    // preparation-token response.
    if (
      !(err instanceof ApiError) ||
      err.status !== 409 ||
      !/preparation\s+is\s+stale/i.test(err.message)
    ) throw err;
    const result = await submit(await headers(undefined));
    return {
      ...result,
      client_timing: {
        preparation_ms: preparationMs,
        preparation_attempts: preparationAttempts,
        dispatch_request_ms: dispatchRequestMs,
        dispatch_network: dispatchNetwork,
        stale_retry: true,
      },
    };
  }
};

// Artifact provenance DAG.
export const getArtifactLineage = (
  handle_id: string,
  opts?: { direction?: "up" | "down" | "both"; max_depth?: number },
) => {
  const q = new URLSearchParams();
  if (opts?.direction) q.set("direction", opts.direction);
  if (opts?.max_depth) q.set("max_depth", String(opts.max_depth));
  const qs = q.toString();
  return resilientFetch(
    `/api/artifacts/${encodeURIComponent(handle_id)}/lineage${qs ? "?" + qs : ""}`,
  ).then(
    json<{
      root: string;
      nodes: Array<{
        artifact_id: string;
        producing_job_id: string | null;
        algorithm: string | null;
        version: string | null;
        params: Record<string, unknown>;
        node_id: string;
        storage: string;
        output_port_name: string | null;
        size_bytes: number | null;
        created_ts: number;
        deleted_ts: number | null;
      }>;
      edges: Array<{
        parent: string;
        child: string;
        consuming_port_name: string | null;
        consuming_job_id: string;
      }>;
    }>,
  );
};

// -- node config -------------------------------------------------------------
//
// The Compute-nodes panel opens a drawer per node that reads and edits
// the fields the node exposes as "editable" (workspace_root, legacy
// roots, node_name, advertised_url).

export const getNodeConfig = (node_id: string) =>
  resilientFetch(`/api/nodes/${node_id}/config`).then(
    json<{ node_id: string; config: NodeEffectiveConfig }>,
  );

export const patchNodeConfig = (
  node_id: string,
  patch: Partial<
    Pick<
      NodeEffectiveConfig,
      | "workspace_root"
      | "legacy_workspace_roots"
      | "pack_dirs"
      | "install_dir"
      | "node_name"
      | "advertised_url"
      | "flops_executor_id"
    >
  >,
) =>
  resilientFetch(`/api/nodes/${node_id}/config`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ patch }),
  }).then(json<{ node_id: string; config: NodeEffectiveConfig }>);

// -- artifacts ---------------------------------------------------------------
//
// The Artifacts page (``/artifacts``) hits these to render the inventory and
// drive per-row / bulk cleanup. The gateway keeps handles in its DB; the
// files themselves live on the producing node. State is either a DB-cheap
// bucket (``pending`` / ``deleted``) or, when the user opts into a live
// filesystem check, one of ``alive`` / ``incomplete`` / ``dead``.

export type ArtifactState =
  | "alive"
  | "incomplete"
  | "dead"
  | "deleted"
  | "pending";

export interface ArtifactRow {
  handle_id: string;
  node_id: string;
  node_name: string | null;
  workflow_id: string | null;
  workflow_name: string | null;
  snapshot_id: string | null;
  job_id: string | null;
  algorithm_name: string | null;
  algorithm_version: string | null;
  output_port_name: string | null;
  tags: string[];
  storage: string;
  path: string;
  size_bytes: number | null;
  created_ts: number;
  deleted_ts: number | null;
  state: ArtifactState;
  live_size_bytes: number | null;
  live_mtime: number | null;
  snapshot_ids?: string[];
  element_count?: number | null;
  partial?: boolean;
  deletion_blocked_reason?: string | null;
}

export interface ArtifactListResponse {
  rows: ArtifactRow[];
  counts: Partial<Record<ArtifactState, number>>;
  total_bytes: number;
  total_rows: number;
  checked: boolean;
}

export interface ArtifactSummary {
  workflows: Array<{
    workflow_id: string;
    workflow_name: string | null;
    total_bytes: number;
    count: number;
    deleted_count: number;
  }>;
  total_bytes: number;
  total_count: number;
}

export const listArtifacts = (opts?: {
  workflow_id?: string;
  snapshot_id?: string;
  job_id?: string;
  node_id?: string;
  state?: ArtifactState;
  check?: boolean;
  limit?: number;
  include_elements?: boolean;
}) => {
  const p = new URLSearchParams();
  if (opts?.workflow_id) p.set("workflow_id", opts.workflow_id);
  if (opts?.snapshot_id) p.set("snapshot_id", opts.snapshot_id);
  if (opts?.job_id) p.set("job_id", opts.job_id);
  if (opts?.node_id) p.set("node_id", opts.node_id);
  if (opts?.state) p.set("state", opts.state);
  if (opts?.check) p.set("check", "1");
  if (opts?.limit !== undefined) p.set("limit", String(opts.limit));
  if (opts?.include_elements) p.set("include_elements", "true");
  const qs = p.toString();
  return resilientFetch(`/api/artifacts${qs ? "?" + qs : ""}`).then(
    json<ArtifactListResponse>,
  );
};

export const getArtifactsSummary = () =>
  resilientFetch("/api/artifacts/summary").then(json<ArtifactSummary>);

export const deleteArtifact = (handle_id: string) =>
  resilientFetch(`/api/artifacts/${handle_id}`, { method: "DELETE" }).then(
    json<{ handle_id: string; state: string; freed_bytes: number | null }>,
  );

export const bulkDeleteArtifacts = (body: {
  workflow_id?: string;
  snapshot_id?: string;
  only_dead?: boolean;
}) =>
  resilientFetch("/api/artifacts/delete-bulk", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  }).then(
    json<{
      requested: number;
      results: Array<{
        handle_id: string;
        state: string;
        freed_bytes?: number;
        error?: string;
      }>;
      freed_bytes_total: number;
    }>,
  );
