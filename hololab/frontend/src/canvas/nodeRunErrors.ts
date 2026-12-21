// Scoped transient error delivery for single-node runs (sync rejections and
// async HTTP-202 Case preflight failures).
//
// Why a lightweight event bus instead of CanvasContext:
//   CanvasContext updates re-render all mounted nodes (200+ on large graphs).
//   Routing per-node transient errors through targeted window CustomEvents lets
//   only the clicked node update its button-anchored error pill while keeping
//   the rest of the canvas untouched.

export const NODE_RUN_ERROR_DURATION_MS = 8000;
const TRACKED_ATTEMPT_TTL_MS = 5 * 60 * 1000;
const ACTIVE_STATES = new Set(["queued", "running", "recovering"]);

const NODE_RUN_ERROR_EVENT = "hololab-node-run-error";
const NODE_RUN_ERROR_CLEAR_EVENT = "hololab-node-run-error-clear";

export interface NodeRunErrorEventDetail {
  workflowId: string;
  caseId: string;
  nodeId: string;
  attemptId?: string;
  message: string;
}

export interface TrackedCaseRun {
  workflowId: string;
  caseId: string;
  /** Graph node ID for single-node runs; null for whole-graph Case runs. */
  nodeId: string | null;
  batchId: string;
  attemptId?: string;
  createdAt: number;
}

export interface AttemptForTracking {
  attempt_id: string;
  case_id: string;
  batch_id: string;
  snapshot_id: string | null;
  state: string;
  error: string | null;
  target_node_id?: string | null;
}

export interface ReconcileTrackedResult {
  nodeErrors: NodeRunErrorEventDetail[];
  wholeGraphErrors: Array<{
    workflowId: string;
    caseId: string;
    attemptId: string;
    message: string;
  }>;
  changed: boolean;
}

const STATE_LABELS: Record<string, string> = {
  failed: "运行失败",
  cancelled: "运行已取消",
  interrupted: "运行已中断",
};

export function formatUnpublishedAttemptError(attempt: Pick<AttemptForTracking, "state" | "error">): string {
  const msg = attempt.error?.trim();
  if (msg) return msg;
  const label = STATE_LABELS[attempt.state] ?? `运行未完成（${attempt.state}）`;
  return `${label}（未生成快照）`;
}

/**
 * Reconcile session-initiated Case runs against the latest ``/cases`` attempts
 * snapshot. Only runs tracked in ``tracked`` (started in the current browser
 * session) can emit transient errors — historical DB failures loaded on page
 * refresh are never replayed.
 */
export function reconcileTrackedCaseAttempts(
  tracked: Map<string, TrackedCaseRun>,
  attempts: readonly AttemptForTracking[],
  handledKeys: Set<string>,
  activeWorkflowId: string | null,
  activeCaseId: string,
  nowMs: number = Date.now(),
): ReconcileTrackedResult {
  const nodeErrors: NodeRunErrorEventDetail[] = [];
  const wholeGraphErrors: ReconcileTrackedResult["wholeGraphErrors"] = [];
  let changed = false;

  if (tracked.size === 0) {
    return { nodeErrors, wholeGraphErrors, changed };
  }

  const byAttemptId = new Map<string, AttemptForTracking>();
  const byBatchCase = new Map<string, AttemptForTracking>();
  for (const attempt of attempts) {
    byAttemptId.set(attempt.attempt_id, attempt);
    byBatchCase.set(`${attempt.batch_id}::${attempt.case_id}`, attempt);
  }

  for (const [key, entry] of Array.from(tracked.entries())) {
    if (nowMs - entry.createdAt > TRACKED_ATTEMPT_TTL_MS) {
      tracked.delete(key);
      changed = true;
      continue;
    }
    if (activeWorkflowId && entry.workflowId !== activeWorkflowId) {
      tracked.delete(key);
      changed = true;
      continue;
    }

    const match =
      (entry.attemptId ? byAttemptId.get(entry.attemptId) : undefined) ??
      byBatchCase.get(`${entry.batchId}::${entry.caseId}`);

    if (!match) continue;

    if (!entry.attemptId) {
      entry.attemptId = match.attempt_id;
    }

    // Still active: keep tracking until terminal or snapshot published.
    if (ACTIVE_STATES.has(match.state)) continue;

    const dedupeKey = match.attempt_id || `${entry.batchId}::${entry.caseId}`;
    tracked.delete(key);
    changed = true;

    if (handledKeys.has(dedupeKey)) continue;
    handledKeys.add(dedupeKey);
    if (handledKeys.size > 256) {
      const oldest = handledKeys.values().next().value;
      if (oldest) handledKeys.delete(oldest);
    }

    // Published snapshot or successful run: no transient preflight error needed.
    // If a published job failed during execution, the node card itself displays
    // the red failed state and tooltip.
    if (match.snapshot_id || (match.state === "done" && !match.error)) {
      continue;
    }

    // Drop silently if the user already switched to another Case/workflow so
    // errors never leak across Case boundaries.
    if (entry.workflowId !== activeWorkflowId || entry.caseId !== activeCaseId) {
      continue;
    }

    const message = formatUnpublishedAttemptError(match);
    const targetNode = entry.nodeId ?? match.target_node_id ?? null;
    if (targetNode) {
      nodeErrors.push({
        workflowId: entry.workflowId,
        caseId: entry.caseId,
        nodeId: targetNode,
        attemptId: match.attempt_id,
        message,
      });
    } else {
      wholeGraphErrors.push({
        workflowId: entry.workflowId,
        caseId: entry.caseId,
        attemptId: match.attempt_id,
        message,
      });
    }
  }

  return { nodeErrors, wholeGraphErrors, changed };
}

export function publishNodeRunError(detail: NodeRunErrorEventDetail): void {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new CustomEvent<NodeRunErrorEventDetail>(NODE_RUN_ERROR_EVENT, { detail }));
}

export function clearNodeRunErrors(scope?: { workflowId?: string | null; caseId?: string }): void {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new CustomEvent(NODE_RUN_ERROR_CLEAR_EVENT, { detail: scope ?? {} }));
}

export function subscribeNodeRunError(
  nodeId: string,
  workflowId: string | null,
  onError: (message: string) => void,
  onClear: () => void,
): () => void {
  if (typeof window === "undefined") return () => {};
  const handleError = (evt: Event) => {
    const detail = (evt as CustomEvent<NodeRunErrorEventDetail>).detail;
    if (!detail || detail.nodeId !== nodeId) return;
    if (workflowId && detail.workflowId && detail.workflowId !== workflowId) return;
    onError(detail.message);
  };
  const handleClear = () => {
    onClear();
  };
  window.addEventListener(NODE_RUN_ERROR_EVENT, handleError);
  window.addEventListener(NODE_RUN_ERROR_CLEAR_EVENT, handleClear);
  return () => {
    window.removeEventListener(NODE_RUN_ERROR_EVENT, handleError);
    window.removeEventListener(NODE_RUN_ERROR_CLEAR_EVENT, handleClear);
  };
}
