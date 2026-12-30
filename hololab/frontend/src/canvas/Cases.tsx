import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { createPortal } from "react-dom";
import { NODE_DRAWER_VIEWER_WIDTH } from "./previewDimensions";
import { CaseCellPreviews } from "./CaseCellPreviews";
import {
  isScopedCaseJobUpdate,
  mergeCaseSnapshotJobUpdate,
  overlayCaseCanvasJobs,
  reconcileSnapshotJobsWithLive,
  resolveCaseDisplayedSnapshot,
  shouldIgnoreLiveCaseSnapshot,
  shouldRefreshCase,
} from "./caseRunRefresh";
import { CaseDropdown } from "./CaseDropdown";
import {
  isAbortError,
  isCaseHttpDegraded,
  isSyncNoticeSuppressedWhileOffline,
  makeCaseActionNotice,
  makeCaseSyncNotice,
  selectVisibleCaseNotice,
  type CaseActionContext,
  type CaseErrorNotice,
} from "./caseErrors";
import {
  clearNodeRunErrors,
  publishNodeRunError,
  reconcileTrackedCaseAttempts,
  type TrackedCaseRun,
} from "./nodeRunErrors";
import {
  CASE_ATTEMPT_STATE_LABELS,
  formatCaseAttemptLabel,
} from "./caseSyncStatus";
import { ApiError, getSnapshot, patchRun, submitTimedCaseNode } from "../api";
import { resilientFetch } from "../net";
import { reportRunTiming, startRunTiming } from "../runTiming";
import { isRunDispatchActive } from "../runPriority";
import { readExactJSON } from "../exactIntegers";
import { newId } from "../newId";
import type {
  CachedIfSelection,
  CasePreviewNodes,
  ComputeNode,
  JobUpdatePayload,
  SnapshotDetail,
  SnapshotJob,
} from "../wire";
import "./cases.css";

const ACTIVE = new Set(["queued", "running", "recovering"]);

export type PinnedIdentityDropRisk = {
  baseVersionId: string;
  affectedCaseCount: number;
};

export function parsePinnedIdentityDropRisk(err: unknown): PinnedIdentityDropRisk | null {
  if (!(err instanceof ApiError) || !err.detail || typeof err.detail !== "object") return null;
  const raw = err.detail as { detail?: Record<string, unknown> } & Record<string, unknown>;
  const detail = raw.detail && typeof raw.detail === "object" ? raw.detail : raw;
  if (detail.code !== "pinned_identity_drop_risk" || typeof detail.base_version_id !== "string") {
    return null;
  }
  return {
    baseVersionId: detail.base_version_id,
    affectedCaseCount: typeof detail.affected_case_count === "number" ? detail.affected_case_count : 0,
  };
}

export async function submitCaseNodeWithPinnedGuard<T>(options: {
  endpoint: string;
  batchId: string;
  caseRevision: string | number;
  submit: (
    endpoint: string,
    body: {
      batch_id: string;
      case_revision: string | number;
      reuse_pinned_head_if_unchanged?: boolean;
      inherit_unrun_identities_from_version_id?: string;
      preserve_unrun_sibling_identities?: boolean;
      allow_drop_pinned_identities?: boolean;
    },
  ) => Promise<T>;
  confirmKeepHistory: (risk: PinnedIdentityDropRisk) => boolean;
  nextBatchId: () => string;
  onRetryBatch?: (retryBatchId: string) => void;
}): Promise<{ cancelled: true } | { cancelled: false; batchId: string; submitted: T }> {
  try {
    const submitted = await options.submit(options.endpoint, {
      batch_id: options.batchId,
      case_revision: options.caseRevision,
      reuse_pinned_head_if_unchanged: true,
    });
    return { cancelled: false, batchId: options.batchId, submitted };
  } catch (err) {
    const risk = parsePinnedIdentityDropRisk(err);
    if (!risk) throw err;
    if (!options.confirmKeepHistory(risk)) {
      return { cancelled: true };
    }
    const retryBatchId = options.nextBatchId();
    options.onRetryBatch?.(retryBatchId);
    const submitted = await options.submit(options.endpoint, {
      batch_id: retryBatchId,
      case_revision: options.caseRevision,
      inherit_unrun_identities_from_version_id: risk.baseVersionId,
      preserve_unrun_sibling_identities: true,
    });
    return { cancelled: false, batchId: retryBatchId, submitted };
  }
}

type Values = Record<string, unknown>;
const EMPTY_VALUES: Values = {};
type Case = { case_id: string; name: string; values: Values; revision: number | string };
type Version = { version_id: string; created_ts: number; favorite: boolean; note: string | null; snapshot_id: string | null };
type Attempt = {
  attempt_id: string;
  case_id: string;
  version_id: string;
  batch_id: string;
  case_revision: string;
  lineage_revision?: string;
  snapshot_id: string | null;
  state: string;
  mode?: string;
  error: string | null;
  target_node_id?: string | null;
  snapshot_published?: boolean;
  provenance: "executed" | "inherited" | "mixed" | null;
  inherited_nodes: number;
  executed_nodes: number;
};
type RunMode = "full" | "incremental";
type CaseData = {
  cases: Case[];
  versions: Version[];
  attempts: Attempt[];
  if_selections?: Record<string, Record<string, CachedIfSelection>>;
};
const EMPTY: CaseData = { cases: [], versions: [], attempts: [], if_selections: {} };
const EMPTY_IF_SELECTIONS: Record<string, CachedIfSelection> = {};

export function attemptRevision(attempt: Pick<Attempt, "case_revision" | "lineage_revision">): string {
  return attempt.lineage_revision ?? attempt.case_revision;
}

export function resolveCaseCanvasState(attempts: Attempt[], selectedCaseId: string) {
  const caseAttempts = attempts.filter(a => a.case_id === selectedCaseId);
  const latest = caseAttempts[0];
  if (!latest) {
    return {
      latest: undefined,
      effective: undefined,
      preservedHistorical: false,
      unpublishedFailure: undefined,
    };
  }
  if (latest.snapshot_id) {
    return {
      latest,
      effective: latest,
      preservedHistorical: false,
      unpublishedFailure: undefined,
    };
  }
  const unpublishedFailure = !ACTIVE.has(latest.state) && (latest.error || latest.state !== "done")
    ? latest
    : undefined;
  const sameCell = latest.target_node_id && !latest.snapshot_published
    ? caseAttempts.find(a =>
      a.snapshot_id && a.version_id === latest.version_id &&
      attemptRevision(a) === attemptRevision(latest))
    : undefined;
  if (sameCell) {
    return {
      latest,
      effective: sameCell,
      preservedHistorical: false,
      unpublishedFailure,
    };
  }
  if ((latest.target_node_id && !latest.snapshot_published) || unpublishedFailure) {
    const priorPublished = caseAttempts.find(a => Boolean(a.snapshot_id));
    if (priorPublished) {
      // Both workflow version changes and Case variable changes are evaluated
      // per-node (unaffected upstream nodes remain valid inputs; affected nodes
      // are marked stale individually by /analyze). Never globally stamp a
      // same-Case prior published snapshot as unusable historical_only.
      return {
        latest,
        effective: priorPublished,
        preservedHistorical: false,
        unpublishedFailure,
      };
    }
  }
  return {
    latest,
    effective: undefined,
    preservedHistorical: false,
    unpublishedFailure,
  };
}

export async function caseApi<T>(
  wid: string,
  suffix = "",
  method = "GET",
  body?: unknown,
  opts?: { signal?: AbortSignal; retries?: number; baseDelayMs?: number; maxDelayMs?: number },
): Promise<T> {
  const normalizedMethod = method.toUpperCase();
  const isRead = normalizedMethod === "GET" || normalizedMethod === "HEAD";
  const response = await resilientFetch(
    `/api/workflows/${encodeURIComponent(wid)}/cases${suffix}`,
    {
      method: normalizedMethod,
      signal: opts?.signal,
      ...(body === undefined ? {} : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
    },
    {
      signal: opts?.signal,
      // Never auto-retry non-idempotent writes (POST/PUT/PATCH/DELETE).
      retryNonIdempotent: false,
      retries: isRead ? (opts?.retries ?? 3) : 1,
      baseDelayMs: opts?.baseDelayMs ?? 350,
      maxDelayMs: opts?.maxDelayMs ?? 1200,
    },
  );
  if (!response.ok) {
    let detail: unknown = response.statusText;
    try {
      detail = await response.json();
    } catch {
      /* ignore non-JSON body */
    }
    throw new ApiError(response.status, detail);
  }
  return readExactJSON<T>(response);
}

export function useCases(wid: string | null, refreshSignal: number, connected = true) {
  const [scoped, setScoped] = useState<{ wid: string; data: CaseData }>();
  const [selection, setSelection] = useState<{ wid: string; id: string }>();
  const [edits, setEdits] = useState<Record<string, { values: Values; revision: Case["revision"] }>>({});
  const [snapshots, setSnapshots] = useState<Record<string, SnapshotDetail>>({});
  const [liveByScope, setLiveByScope] = useState<
    Record<string, { snapshotId: string; jobs: SnapshotJob[] }>
  >({});
  const liveBySnapshotRef = useRef<Map<string, SnapshotJob[]>>(new Map());
  const inFlightSnapshotsRef = useRef<Set<string>>(new Set());
  const pendingSnapshotRefetchRef = useRef<Set<string>>(new Set());
  const snapshotFetchSeqRef = useRef<Map<string, number>>(new Map());
  const snapshotsRef = useRef(snapshots);
  snapshotsRef.current = snapshots;
  const [matrixOpen, setMatrixOpen] = useState(false);
  const matrixTrigger = useRef<HTMLButtonElement>(null);
  const [allVersions, setAllVersions] = useState(false);
  const [actionError, setActionError] = useState<CaseErrorNotice | null>(null);
  const [syncError, setSyncError] = useState<CaseErrorNotice | null>(null);
  const currentWid = useRef(wid);
  currentWid.current = wid;
  const connectedRef = useRef(connected);
  connectedRef.current = connected;
  const editsRef = useRef(edits);
  editsRef.current = edits;
  const saving = useRef(new Map<string, Promise<Case["revision"]>>());
  const refreshGeneration = useRef(0);
  const refreshAbortRef = useRef<AbortController | null>(null);
  const refreshInFlightRef = useRef(false);
  const actionGeneration = useRef(0);
  const trackedRunsRef = useRef(new Map<string, TrackedCaseRun>());
  const handledAttemptsRef = useRef(new Set<string>());
  const [trackedPendingCount, setTrackedPendingCount] = useState(0);
  const ifRefreshSeqRef = useRef<Record<string, number>>({});
  const [ifRefreshingByKey, setIfRefreshingByKey] = useState<Record<string, boolean>>({});
  const selectedRef = useRef("");
  const data = scoped?.wid === wid ? scoped.data : EMPTY;
  const storedSelection = wid ? sessionStorage.getItem(`hololab.case.${wid}`) : null;
  const preferred = selection?.wid === wid ? selection?.id : storedSelection;
  const selected = preferred && data.cases.some(c => c.case_id === preferred)
    ? preferred : data.cases[0]?.case_id ?? "";
  selectedRef.current = selected;
  const editKey = JSON.stringify([wid, selected]);
  const draft = edits[editKey];
  const currentCase = data.cases.find(c => c.case_id === selected);
  const { latest, effective, preservedHistorical, unpublishedFailure } = useMemo(
    () => resolveCaseCanvasState(data.attempts, selected),
    [data.attempts, selected],
  );
  const { snapshot } = resolveCaseDisplayedSnapshot(data.attempts, selected, effective, snapshots);
  const caseScoped = Boolean(wid);
  const active = data.attempts.some(a => ACTIVE.has(a.state));

  const reportActionError = useCallback((err: unknown, context: CaseActionContext = "action") => {
    if (isAbortError(err)) return;
    setActionError(makeCaseActionNotice(err, context, connectedRef.current));
  }, []);

  const setError = useCallback((input: unknown, context: CaseActionContext = "action") => {
    if (input === "" || input === null || input === undefined) {
      setActionError(null);
      return;
    }
    if (isAbortError(input)) return;
    setActionError(makeCaseActionNotice(input, context, connectedRef.current));
  }, []);

  const dismissError = useCallback(() => {
    if (actionError) {
      setActionError(null);
      return;
    }
    setSyncError(null);
  }, [actionError]);

  const refresh = useCallback(async (mode: "background" | "explicit" = "background") => {
    if (!wid) return false;
    if (mode === "background" && refreshInFlightRef.current) return false;
    if (mode === "explicit") {
      refreshAbortRef.current?.abort();
    }
    const generation = ++refreshGeneration.current;
    const controller = new AbortController();
    refreshAbortRef.current = controller;
    refreshInFlightRef.current = true;
    try {
      const payload = await caseApi<CaseData>(
        wid,
        allVersions ? "?all_versions=true" : "",
        "GET",
        undefined,
        { signal: controller.signal },
      );
      if (!Array.isArray(payload?.cases)) return false;
      if (currentWid.current === wid && refreshGeneration.current === generation) {
        setScoped({ wid, data: payload });
        setSyncError((prev) => (prev?.channel === "cases" ? null : prev));
        return true;
      }
      return false;
    } catch (err) {
      if (isAbortError(err)) return false;
      if (currentWid.current === wid && refreshGeneration.current === generation) {
        const nextNotice = makeCaseSyncNotice(err, "cases", connectedRef.current);
        if (nextNotice) {
          setSyncError(nextNotice);
        } else {
          setSyncError((prev) =>
            prev?.channel === "cases" && isSyncNoticeSuppressedWhileOffline(prev, connectedRef.current)
              ? null
              : prev,
          );
        }
      }
      return false;
    } finally {
      if (refreshAbortRef.current === controller) {
        refreshAbortRef.current = null;
        refreshInFlightRef.current = false;
      }
    }
  }, [wid, allVersions]);

  const effectiveSidRef = useRef(effective?.snapshot_id ?? null);
  effectiveSidRef.current = effective?.snapshot_id ?? null;

  const fetchSnapshotIntoCache = useCallback(
    async (snapshotId: string, cancelled?: () => boolean) => {
      if (inFlightSnapshotsRef.current.has(snapshotId)) {
        // Queue one follow-up fetch instead of dropping updates that arrive
        // while an earlier slow GET /snapshots/{id} is still in flight.
        pendingSnapshotRefetchRef.current.add(snapshotId);
        return;
      }
      inFlightSnapshotsRef.current.add(snapshotId);
      const seq = (snapshotFetchSeqRef.current.get(snapshotId) ?? 0) + 1;
      snapshotFetchSeqRef.current.set(snapshotId, seq);
      try {
        const result = await getSnapshot(snapshotId);
        if (
          cancelled?.() ||
          currentWid.current !== wid ||
          snapshotFetchSeqRef.current.get(snapshotId) !== seq
        ) {
          return;
        }
        const buffered = liveBySnapshotRef.current.get(snapshotId);
        const reconciled: SnapshotDetail = buffered?.length
          ? { ...result, jobs: reconcileSnapshotJobsWithLive(result.jobs, buffered) }
          : result;
        setSnapshots((previous) => ({ ...previous, [snapshotId]: reconciled }));
        if (effectiveSidRef.current === snapshotId) {
          setSyncError((prev) => (prev?.channel === "snapshot" ? null : prev));
        }
      } catch (err) {
        if (isAbortError(err)) return;
        if (!cancelled?.() && currentWid.current === wid && effectiveSidRef.current === snapshotId) {
          const nextNotice = makeCaseSyncNotice(err, "snapshot", connectedRef.current);
          if (nextNotice) {
            setSyncError(nextNotice);
          } else {
            setSyncError((prev) =>
              prev?.channel === "snapshot" && isSyncNoticeSuppressedWhileOffline(prev, connectedRef.current)
                ? null
                : prev,
            );
          }
        }
      } finally {
        inFlightSnapshotsRef.current.delete(snapshotId);
        if (
          pendingSnapshotRefetchRef.current.delete(snapshotId) &&
          !cancelled?.() &&
          currentWid.current === wid
        ) {
          void fetchSnapshotIntoCache(snapshotId, cancelled);
        }
      }
    },
    [wid],
  );

  const runningSnapshots = useRef(new Set<string>());
  const knownAttemptsRef = useRef(data.attempts);
  knownAttemptsRef.current = data.attempts;

  const onJobUpdate = useCallback(
    (job: JobUpdatePayload) => {
      if (!isScopedCaseJobUpdate(wid, selected, job)) return;
      const snapshotId = job.snapshot_id;
      const existingLive = liveBySnapshotRef.current.get(snapshotId) ?? [];
      const mergedLive = mergeCaseSnapshotJobUpdate(existingLive, job);
      if (liveBySnapshotRef.current.size >= 64 && !liveBySnapshotRef.current.has(snapshotId)) {
        liveBySnapshotRef.current.delete(liveBySnapshotRef.current.keys().next().value!);
      }
      liveBySnapshotRef.current.set(snapshotId, mergedLive);

      setSnapshots((previous) => {
        const loaded = previous[snapshotId];
        if (!loaded) return previous;
        const nextJobs = mergeCaseSnapshotJobUpdate(loaded.jobs, job);
        if (nextJobs === loaded.jobs) return previous;
        return { ...previous, [snapshotId]: { ...loaded, jobs: nextJobs } };
      });

      // Ignore delayed frames from an older, already-superseded attempt.
      const scopeKey = JSON.stringify([wid, selected]);
      setLiveByScope((previous) => {
        const currentLiveSid = previous[scopeKey]?.snapshotId;
        if (
          shouldIgnoreLiveCaseSnapshot(
            knownAttemptsRef.current,
            selected,
            snapshotId,
            effectiveSidRef.current,
            currentLiveSid,
          )
        ) {
          return previous;
        }
        return {
          ...previous,
          [scopeKey]: { snapshotId, jobs: mergedLive },
        };
      });

      if (shouldRefreshCase(runningSnapshots.current, wid, selected, job)) {
        void refresh("explicit");
        void fetchSnapshotIntoCache(snapshotId);
      }
    },
    [wid, selected, refresh, fetchSnapshotIntoCache],
  );

  useEffect(() => {
    refreshAbortRef.current?.abort();
    trackedRunsRef.current.clear();
    setTrackedPendingCount(0);
    clearNodeRunErrors({ workflowId: wid });
    setActionError(null);
    setSyncError(null);
    return () => {
      refreshAbortRef.current?.abort();
    };
  }, [wid]);

  useEffect(() => {
    void refresh("explicit");
  }, [refresh, refreshSignal]);

  const prevConnectedRef = useRef(connected);
  useEffect(() => {
    const wasConnected = prevConnectedRef.current;
    prevConnectedRef.current = connected;
    if (!connected) {
      setSyncError((prev) => (isSyncNoticeSuppressedWhileOffline(prev, false) ? null : prev));
      return;
    }
    if (!wasConnected && wid) {
      void refresh("explicit");
      const activeSid = effectiveSidRef.current;
      if (activeSid && !snapshotsRef.current[activeSid]) {
        void fetchSnapshotIntoCache(activeSid);
      }
    }
  }, [connected, wid, refresh, fetchSnapshotIntoCache]);

  useEffect(() => {
    clearNodeRunErrors({ workflowId: wid, caseId: selected });
    setSyncError((prev) => (prev?.channel === "snapshot" ? null : prev));
  }, [wid, selected]);

  useEffect(() => {
    if (!wid || trackedRunsRef.current.size === 0) return;
    const result = reconcileTrackedCaseAttempts(
      trackedRunsRef.current,
      data.attempts,
      handledAttemptsRef.current,
      wid,
      selected,
    );
    if (result.changed) {
      setTrackedPendingCount(trackedRunsRef.current.size);
    }
    for (const nodeErr of result.nodeErrors) {
      publishNodeRunError(nodeErr);
    }
    if (result.wholeGraphErrors.length > 0) {
      setError(result.wholeGraphErrors[0].message, "run");
    }
  }, [wid, selected, data.attempts, setError]);

  useEffect(() => {
    if (!wid) return;
    const intervalMs = trackedPendingCount > 0 ? 500 : active || matrixOpen ? 1200 : 4500;
    const timer = window.setInterval(
      () => { if (!isRunDispatchActive()) void refresh("background"); },
      intervalMs,
    );
    return () => window.clearInterval(timer);
  }, [wid, active, matrixOpen, trackedPendingCount, refresh]);

  const sid = effective?.snapshot_id;
  const effectiveAttemptId = effective?.attempt_id;
  const state = effective?.state;
  useEffect(() => {
    if (!sid) return;
    let cancelled = false;
    const load = () => fetchSnapshotIntoCache(sid, () => cancelled);
    void load();
    const timer = state && ACTIVE.has(state) ? window.setInterval(() => void load(), 1200) : undefined;
    return () => { cancelled = true; window.clearInterval(timer); };
  }, [sid, effectiveAttemptId, state, fetchSnapshotIntoCache]);

  const select = (id: string) => {
    if (!wid) return;
    sessionStorage.setItem(`hololab.case.${wid}`, id);
    setSelection({ wid, id });
  };
  const edit = (values: Values) => {
    if (!currentCase) return;
    const next = { ...editsRef.current, [editKey]: { values, revision: draft?.revision ?? currentCase.revision } };
    editsRef.current = next;
    setEdits(next);
  };
  const save = async (cid: string): Promise<Case["revision"] | undefined> => {
    if (!wid) return;
    const slot = JSON.stringify([wid, cid]);
    const prior = saving.current.get(slot);
    if (prior) {
      const revision = await prior;
      return editsRef.current[slot] ? await save(cid) : revision;
    }
    const pending = editsRef.current[slot];
    if (!pending) return;
    const task = (async () => {
      const result = await caseApi<Case>(wid, `/${encodeURIComponent(cid)}/values`, "PUT", pending);
      const next = { ...editsRef.current };
      if (next[slot] === pending) delete next[slot];
      else if (next[slot]) next[slot] = { ...next[slot], revision: result.revision };
      editsRef.current = next;
      setEdits(next);
      ++refreshGeneration.current;
      setScoped(previous => previous?.wid === wid ? {
        wid, data: { ...previous.data, cases: previous.data.cases.map(row => row.case_id === cid ? { ...row, ...result } : row) },
      } : previous);
      setActionError(null);
      return result.revision;
    })();
    saving.current.set(slot, task);
    try { return await task; } finally { saving.current.delete(slot); }
  };
  const create = async (name: string) => {
    if (!wid) return false;
    setActionError(null);
    await save(selected);
    const row = await caseApi<Case>(wid, "", "POST", { name, copy_from: selected || null });
    await refresh("explicit");
    if (currentWid.current === wid) select(row.case_id);
    return true;
  };
  const rename = async (id: string, name: string) => {
    if (!wid) return;
    const row = await caseApi<Pick<Case, "case_id" | "name">>(wid, `/${encodeURIComponent(id)}/name`, "PATCH", { name });
    ++refreshGeneration.current;
    setScoped(previous => previous?.wid === wid ? {
      wid, data: { ...previous.data, cases: previous.data.cases.map(item => item.case_id === id ? { ...item, name: row.name } : item) },
    } : previous);
    setActionError(null);
  };
  const remove = async (id: string) => {
    if (!wid) return;
    const currentRows = scoped?.wid === wid ? scoped.data.cases : [];
    const removedIdx = currentRows.findIndex(item => item.case_id === id);
    try {
      await caseApi<{ case_id: string; archived: boolean }>(
        wid,
        `/${encodeURIComponent(id)}`,
        "DELETE",
      );
    } catch (err) {
      if (err instanceof ApiError && (err.status === 404 || err.status === 409)) {
        void refresh("explicit");
      }
      throw err;
    }
    const slot = JSON.stringify([wid, id]);
    if (editsRef.current[slot]) {
      const nextEdits = { ...editsRef.current };
      delete nextEdits[slot];
      editsRef.current = nextEdits;
      setEdits(nextEdits);
    }
    const remaining = currentRows.filter(item => item.case_id !== id);
    if (selectedRef.current === id) {
      const fallback = remaining[Math.max(0, removedIdx - 1)] ?? remaining[0];
      if (fallback) {
        select(fallback.case_id);
      } else {
        sessionStorage.removeItem(`hololab.case.${wid}`);
        setSelection(undefined);
      }
    }
    ++refreshGeneration.current;
    setScoped(previous => previous?.wid === wid ? {
      wid, data: { ...previous.data, cases: previous.data.cases.filter(item => item.case_id !== id) },
    } : previous);
    setActionError(null);
    await refresh("explicit");
  };
  const reorder = async (nextIds: string[], expectedOrder: string[]) => {
    if (!wid) return;
    const previousCases = scoped?.wid === wid ? scoped.data.cases : [];
    const byId = new Map(previousCases.map(item => [item.case_id, item]));
    const optimistic = nextIds
      .map(cid => byId.get(cid))
      .filter((item): item is Case => Boolean(item));
    if (optimistic.length === previousCases.length) {
      ++refreshGeneration.current;
      setScoped(previous => previous?.wid === wid ? {
        wid, data: { ...previous.data, cases: optimistic },
      } : previous);
    }
    try {
      const result = await caseApi<{ cases: Case[] }>(wid, "/order", "PUT", {
        case_ids: nextIds,
        expected_order: expectedOrder,
      });
      if (currentWid.current !== wid) return;
      ++refreshGeneration.current;
      setScoped(previous => previous?.wid === wid ? {
        wid, data: { ...previous.data, cases: result.cases },
      } : previous);
      setActionError(null);
    } catch (err) {
      if (currentWid.current === wid) {
        ++refreshGeneration.current;
        setScoped(previous => previous?.wid === wid ? {
          wid, data: { ...previous.data, cases: previousCases },
        } : previous);
        if (err instanceof ApiError && (err.status === 404 || err.status === 409)) {
          void refresh("explicit");
        }
      }
      throw err;
    }
  };
  const reloadValues = async () => {
    if (!wid || !draft || !window.confirm("放弃当前 Case 中未保存的值？")) return;
    const actionGen = ++actionGeneration.current;
    setActionError(null);
    refreshAbortRef.current?.abort();
    const generation = ++refreshGeneration.current;
    try {
      const payload = await caseApi<CaseData>(wid, allVersions ? "?all_versions=true" : "");
      if (!Array.isArray(payload?.cases)) return;
      if (currentWid.current !== wid) return;
      if (refreshGeneration.current === generation) {
        setScoped({ wid, data: payload });
        setSyncError((prev) => (prev?.channel === "cases" ? null : prev));
      }
      if (editsRef.current[editKey] !== draft) return;
      const next = { ...editsRef.current };
      delete next[editKey];
      editsRef.current = next;
      setEdits(next);
    } catch (err) {
      if (currentWid.current === wid && actionGeneration.current === actionGen) {
        reportActionError(err, "reload");
      }
    }
  };
  const starVersion = async (version: Version) => {
    if (!wid) return;
    const actionGen = ++actionGeneration.current;
    setActionError(null);
    try {
      if (version.snapshot_id) await patchRun(wid, version.snapshot_id, { favorite: !version.favorite });
      else await caseApi(wid, `/versions/${version.version_id}`, "PATCH", { favorite: !version.favorite });
      await refresh("explicit");
    } catch (err) {
      if (currentWid.current === wid && actionGeneration.current === actionGen) {
        reportActionError(err, "star");
      }
    }
  };

  // Keep the idempotency key when an answer is lost. A successful request
  // clears it so an explicit later retry submits a fresh full execution.
  const batchKeys = useRef(new Map<string, string>());
  const run = async (
    ids: string[], versionId: string | null = null, mode: RunMode = "incremental",
    workflow = wid,
  ) => {
    if (!workflow) return;
    if (!ids.length || ids.some(id => !id)) throw new Error("请选择要运行的 Case。");
    const actionGen = ++actionGeneration.current;
    setActionError(null);
    const key = JSON.stringify([workflow, versionId, [...ids].sort(), mode]);
    const batchId = batchKeys.current.get(key) ?? newId();
    batchKeys.current.set(key, batchId);
    try {
      if (wid === workflow) await Promise.all(ids.map(save));
      const created = await caseApi<{
        batch_id?: string;
        attempts?: Array<{ case_id: string; attempt_id: string }>;
      }>(workflow, "/batches", "POST", { batch_id: batchId, version_id: versionId, case_ids: ids, mode });
      batchKeys.current.delete(key);
      const now = Date.now();
      for (const cid of ids) {
        const attemptId = created?.attempts?.find(a => a.case_id === cid)?.attempt_id;
        trackedRunsRef.current.set(`${batchId}::${cid}`, {
          workflowId: workflow,
          caseId: cid,
          nodeId: null,
          batchId,
          attemptId,
          createdAt: now,
        });
      }
      setTrackedPendingCount(trackedRunsRef.current.size);
      await refresh("explicit");
    } catch (err) {
      if (currentWid.current === workflow && actionGeneration.current === actionGen) {
        reportActionError(err, "run");
      }
      throw err;
    }
  };

  const runSelected = async (savedWorkflow: string) => {
    if (wid) {
      if (wid !== savedWorkflow || currentWid.current !== wid) {
        throw new Error("工作流已切换，请重新运行。");
      }
      return run([selected]);
    }
    const created = await caseApi<CaseData>(savedWorkflow);
    if (created.cases.length !== 1) throw new Error("请选择要运行的 Case。");
    return run([created.cases[0].case_id], null, "incremental", savedWorkflow);
  };

  const manualInFlight = useRef(new Set<string>());
  const runNode = async (nodeId: string, saveWorkflow: () => Promise<void>, timing?: {
    inputAt: number; setTimeoutHandler: (callback: () => void) => void;
  }) => {
    if (!wid || !currentCase) throw new Error("Case 正在加载，请稍后重试。");
    const cid = currentCase.case_id;
    const slot = JSON.stringify([wid, cid, nodeId]);
    if (manualInFlight.current.has(slot)) return;
    manualInFlight.current.add(slot);
    const started = performance.now();
    const operation = timing && startRunTiming(wid, nodeId, timing.inputAt, "case_node");
    if (operation && timing) timing.setTimeoutHandler(() => reportRunTiming(operation, "timeout", {
      ui_timeout_ms: performance.now() - timing.inputAt,
    }));
    try {
      await saveWorkflow();
      if (currentWid.current !== wid) throw new Error("工作流已切换，请重新运行节点。");
      const revision = await save(cid) ?? currentCase.revision;
      const requestKey = JSON.stringify([slot, revision]);
      const batchId = batchKeys.current.get(requestKey) ?? newId();
      batchKeys.current.set(requestKey, batchId);
      const saved = performance.now();
      const trackKey = `${batchId}::${cid}`;
      trackedRunsRef.current.set(trackKey, {
        workflowId: wid,
        caseId: cid,
        nodeId,
        batchId,
        createdAt: Date.now(),
      });
      setTrackedPendingCount(trackedRunsRef.current.size);
      let submitted: {
        batch_id?: string;
        attempts?: Array<{ case_id: string; attempt_id: string }>;
      } | undefined;
      let activeTrackKey = trackKey;
      let acceptedBatchId = batchId;
      const endpoint = `/api/workflows/${encodeURIComponent(wid)}/cases/${encodeURIComponent(cid)}/nodes/${encodeURIComponent(nodeId)}/run`;
      try {
        const outcome = await submitCaseNodeWithPinnedGuard<{
          batch_id?: string;
          attempts?: Array<{ case_id: string; attempt_id: string }>;
        }>({
          endpoint,
          batchId,
          caseRevision: revision,
          submit: (url, body) => submitTimedCaseNode(url, body, operation),
          confirmKeepHistory: (risk) =>
            window.confirm(
              `当前画布改动可能使 ${risk.affectedCaseCount} 个 Case 丢失历史固定节点继承。\n\n` +
              `点击“确定”：保留历史节点身份继续运行（推荐）；\n点击“取消”：取消本次运行。`,
            ),
          nextBatchId: newId,
          onRetryBatch: (retryBatchId) => {
            batchKeys.current.set(requestKey, retryBatchId);
            const retryTrackKey = `${retryBatchId}::${cid}`;
            trackedRunsRef.current.delete(activeTrackKey);
            activeTrackKey = retryTrackKey;
            trackedRunsRef.current.set(retryTrackKey, {
              workflowId: wid,
              caseId: cid,
              nodeId,
              batchId: retryBatchId,
              createdAt: Date.now(),
            });
            setTrackedPendingCount(trackedRunsRef.current.size);
          },
        });
        if (outcome.cancelled) {
          trackedRunsRef.current.delete(activeTrackKey);
          setTrackedPendingCount(trackedRunsRef.current.size);
          batchKeys.current.delete(requestKey);
          return;
        }
        acceptedBatchId = outcome.batchId;
        submitted = outcome.submitted;
      } catch (err) {
        trackedRunsRef.current.delete(activeTrackKey);
        setTrackedPendingCount(trackedRunsRef.current.size);
        throw err;
      }
      const attemptId = submitted?.attempts?.find(a => a.case_id === cid)?.attempt_id;
      const existing = trackedRunsRef.current.get(activeTrackKey);
      if (existing && attemptId) {
        existing.attemptId = attemptId;
      }
      if (timing) reportRunTiming(operation, "summary", {
        outcome: "accepted", request_id: acceptedBatchId,
        input_delay_ms: Math.max(0, started - timing.inputAt),
        save_duration_ms: saved - started, click_to_save_ms: saved - timing.inputAt,
        click_to_dispatch_response_ms: performance.now() - timing.inputAt,
      });
      batchKeys.current.delete(requestKey);
      // Admission already committed (HTTP 202); reconcile attempts in the
      // background so runClickPending clears immediately and live WS running
      // updates render without waiting for an extra GET /cases round-trip.
      void refresh("explicit");
    } finally {
      manualInFlight.current.delete(slot);
    }
  };

  const retrySync = useCallback(async () => {
    await refresh("explicit");
    const activeSid = effectiveSidRef.current;
    if (activeSid) {
      await fetchSnapshotIntoCache(activeSid);
    }
  }, [refresh, fetchSnapshotIntoCache]);

  const notice = selectVisibleCaseNotice(actionError, syncError, connected);
  const error = notice?.message ?? "";
  const httpDegraded = isCaseHttpDegraded(syncError, connected);

  const scopeKey = JSON.stringify([wid, selected]);
  const rawLiveOverlay = liveByScope[scopeKey];
  const liveSuperseded = Boolean(
    rawLiveOverlay &&
      rawLiveOverlay.snapshotId !== effective?.snapshot_id &&
      data.attempts.some(
        (a) => a.case_id === selected && a.snapshot_id === rawLiveOverlay.snapshotId,
      ),
  );
  const liveOverlay = liveSuperseded ? undefined : rawLiveOverlay;
  const baseCanvasJobs = useMemo(
    () =>
      snapshot?.jobs.map((job) => ({
        ...job,
        snapshot_id: snapshot.snapshot_id,
        ...(preservedHistorical ? { historical_only: true } : {}),
      })) ?? [],
    [snapshot, preservedHistorical],
  );
  const canvasJobs = useMemo(
    () =>
      overlayCaseCanvasJobs(
        baseCanvasJobs,
        liveOverlay?.snapshotId,
        liveOverlay?.jobs,
        effective?.snapshot_id,
        Boolean(liveOverlay?.snapshotId && snapshots[liveOverlay.snapshotId]),
      ),
    [baseCanvasJobs, liveOverlay, effective?.snapshot_id, snapshots],
  );

  const refreshIfSelection = useCallback(async (
    nodeId: string,
    payload: {
      condition?: string;
      condition_binding?: string | null;
      variables?: Record<string, unknown>;
      variable_values?: Record<string, unknown>;
    },
  ) => {
    const reqWid = currentWid.current;
    const reqCid = selectedRef.current;
    if (!reqWid || !reqCid) return;
    const seqKey = JSON.stringify([reqWid, reqCid, nodeId]);
    const seq = (ifRefreshSeqRef.current[seqKey] ?? 0) + 1;
    ifRefreshSeqRef.current[seqKey] = seq;
    setIfRefreshingByKey(prev => ({ ...prev, [seqKey]: true }));
    try {
      const entry = await caseApi<CachedIfSelection>(
        reqWid,
        `/${encodeURIComponent(reqCid)}/nodes/${encodeURIComponent(nodeId)}/refresh-selection`,
        "POST",
        payload,
      );
      if (ifRefreshSeqRef.current[seqKey] !== seq || currentWid.current !== reqWid) {
        return;
      }
      setScoped(previous => {
        if (!previous || previous.wid !== reqWid) return previous;
        const prevMap = previous.data.if_selections ?? {};
        const prevCase = prevMap[reqCid] ?? {};
        return {
          wid: reqWid,
          data: {
            ...previous.data,
            if_selections: {
              ...prevMap,
              [reqCid]: {
                ...prevCase,
                [nodeId]: entry,
              },
            },
          },
        };
      });
      if (selectedRef.current === reqCid) {
        setActionError(null);
      }
    } catch (err) {
      if (
        ifRefreshSeqRef.current[seqKey] === seq &&
        currentWid.current === reqWid &&
        selectedRef.current === reqCid
      ) {
        reportActionError(err, "action");
      }
    } finally {
      if (ifRefreshSeqRef.current[seqKey] === seq) {
        setIfRefreshingByKey(prev => {
          if (!prev[seqKey]) return prev;
          const next = { ...prev };
          delete next[seqKey];
          return next;
        });
      }
    }
  }, [reportActionError]);

  const ifRefreshingByNode = useMemo(() => {
    if (!wid || !selected) return {};
    const out: Record<string, boolean> = {};
    const prefix = JSON.stringify([wid, selected, ""]).slice(0, -2);
    for (const [k, active] of Object.entries(ifRefreshingByKey)) {
      if (!active || !k.startsWith(prefix)) continue;
      try {
        const [, , nid] = JSON.parse(k) as [string, string, string];
        if (nid) out[nid] = true;
      } catch { /* ignore */ }
    }
    return out;
  }, [wid, selected, ifRefreshingByKey]);

  const activeCaseIds = useMemo(
    () => new Set(data.attempts.filter(a => ACTIVE.has(a.state)).map(a => a.case_id)),
    [data.attempts],
  );

  const ifSelections = data.if_selections?.[selected] ?? EMPTY_IF_SELECTIONS;

  return {
    data, selected, select, caseScoped, snapshot, canvasJobs, onJobUpdate,
    latestAttempt: latest, effectiveAttempt: effective, preservedHistorical, unpublishedFailure,
    values: draft?.values ?? currentCase?.values ?? EMPTY_VALUES,
    ifSelections, ifRefreshingByNode, refreshIfSelection, activeCaseIds,
    allVersions, setAllVersions, starVersion, reloadValues,
    dirty: !!draft, edit, save, create, rename, remove, reorder, run, runSelected, runNode, matrixOpen, setMatrixOpen, matrixTrigger,
    connected, notice, error, httpDegraded, setError, reportActionError, dismissError, retrySync,
  };
}

type CasesState = ReturnType<typeof useCases>;
const labels: Record<string, string> = CASE_ATTEMPT_STATE_LABELS;

export function CaseErrorBanner({ notice, onRetry, onDismiss }: {
  notice: CaseErrorNotice | null;
  onRetry?: () => void;
  onDismiss?: () => void;
}) {
  if (!notice) return null;
  const severity = notice.source === "sync" && notice.kind === "transport" ? "warning" : "error";
  return <div className="hl-case-alert" role="alert" data-severity={severity} data-error-source={notice.source}>
    <span className="hl-case-alert-text">{notice.message}</span>
    <span className="hl-case-alert-actions">
      {notice.retryable && onRetry && (
        <button type="button" className="hl-case-alert-btn" onClick={onRetry}>重试</button>
      )}
      {notice.dismissible && onDismiss && (
        <button type="button" className="hl-case-alert-close" aria-label="关闭错误提示" title="关闭错误提示" onClick={onDismiss}>×</button>
      )}
    </span>
  </div>;
}

export function CaseSelector({ cases, beforeRun }: {
  cases: CasesState; beforeRun: () => Promise<void>; onOpenSnapshot?: (id: string) => void;
}) {
  return <>
    <div className="hl-case-selector nodrag nopan">
      <CaseDropdown rows={cases.data.cases} selected={cases.selected} onSelect={cases.select}
        connected={cases.connected}
        activeCaseIds={cases.activeCaseIds}
        onRename={cases.rename}
        onDelete={cases.remove}
        onReorder={cases.reorder}
        onCreate={async name => {
          await beforeRun();
          return cases.create(name);
        }} />
      <button ref={cases.matrixTrigger} type="button" className="hl-icon-button hl-button--ghost hl-case-matrix-toggle"
        aria-label="快照 × Cases" title="打开全屏 Cases 矩阵" aria-haspopup="dialog" aria-expanded={cases.matrixOpen}
        onClick={() => cases.setMatrixOpen(!cases.matrixOpen)}>
        <svg aria-hidden="true" width="15" height="15" viewBox="0 0 16 16" fill="none"
          stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" strokeLinejoin="round">
          <rect x="2" y="2.5" width="12" height="11" rx="1.5" />
          <path d="M2 6.25h12M6.25 6.25v7.25M2 10h12" />
        </svg>
      </button>
      <CaseErrorBanner notice={cases.notice} onRetry={() => void cases.retrySync()} onDismiss={cases.dismissError} />
    </div>
  </>;
}

const EMPTY_PREVIEW_NODES: CasePreviewNodes = {};

export function latestAttemptByCase<T extends Pick<Attempt, "case_id">>(attempts: T[]): Map<string, T> {
  const latest = new Map<string, T>();
  for (const attempt of attempts) {
    if (!latest.has(attempt.case_id)) latest.set(attempt.case_id, attempt);
  }
  return latest;
}

export function CasesMatrix({ cases, onOpen, beforeRun, workflowId, previewNodes, computeNodesById }: {
  cases: CasesState; onOpen: (id: string) => void; beforeRun: () => Promise<void>;
  workflowId: string; previewNodes: CasePreviewNodes; computeNodesById: Record<string, ComputeNode>;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const scrollRoot = useRef<HTMLDivElement>(null);
  const [expanded, setExpanded] = useState<string | null>(null);
  useEffect(() => {
    const modal = dialog.current;
    modal?.showModal();
    return () => modal?.close();
  }, []);
  const close = () => {
    dialog.current?.close();
    cases.matrixTrigger.current?.focus();
    cases.setMatrixOpen(false);
  };
  const openSnapshot = (id: string) => {
    close();
    onOpen(id);
  };
  const [versionId, setVersionId] = useState<string>();
  const [checked, setChecked] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const { versions, attempts } = cases.data;
  const visibleCaseIdSet = useMemo(
    () => new Set(cases.data.cases.map(item => item.case_id)),
    [cases.data.cases],
  );
  const activeChecked = useMemo(
    () => checked.filter(id => visibleCaseIdSet.has(id)),
    [checked, visibleCaseIdSet],
  );
  // Commit cells in table order. A new set of columns or rows restarts
  // the metadata queue and unmounts viewers from the old selection.
  const gridKey = JSON.stringify([
    versions.map(item => item.version_id), cases.data.cases.map(item => item.case_id),
  ]);
  const version = versions.find(v => v.version_id === versionId) ?? versions[0];
  const cells = new Map<string, Attempt[]>();
  for (const attempt of attempts) {
    const key = JSON.stringify([attempt.case_id, attempt.version_id]);
    const history = cells.get(key) ?? [];
    history.push(attempt);
    cells.set(key, history);
  }
  const latestByCase = latestAttemptByCase(attempts);
  const inputPreviewNodes = useMemo<CasePreviewNodes>(
    () => (previewNodes.input ? { input: previewNodes.input } : EMPTY_PREVIEW_NODES),
    [previewNodes.input],
  );
  const outputPreviewNodes = useMemo<CasePreviewNodes>(
    () => (previewNodes.output ? { output: previewNodes.output } : EMPTY_PREVIEW_NODES),
    [previewNodes.output],
  );
  const expandedTarget = expanded ? (JSON.parse(expanded) as [string, string, string | null, string]) : undefined;
  const expandedCasesColumn = expandedTarget?.[3] === "input";
  const expandedVersion = expandedTarget && expandedTarget[3] !== "input" ? expandedTarget[1] : undefined;
  const hasExpandedVersion = versions.some(item => item.version_id === expandedVersion);
  const tableWidth = `calc(${expandedCasesColumn ? "var(--hl-case-name-expanded-width)" : "var(--hl-case-name-width)"} + var(--hl-case-version-width) * ${versions.length - Number(hasExpandedVersion)}${hasExpandedVersion ? " + var(--hl-case-expanded-width)" : ""})`;
  return createPortal(<dialog ref={dialog} className="hl-cases-matrix nodrag nopan nowheel"
    style={{ "--hl-case-viewer-width": `${NODE_DRAWER_VIEWER_WIDTH}px` } as CSSProperties}
    aria-label="快照 × Cases" onCancel={event => { event.preventDefault(); close(); }}>
    <header><strong>快照 × Cases</strong>
      <label><input type="checkbox" checked={cases.allVersions} onChange={e => {
        setExpanded(null);
        cases.setAllVersions(e.target.checked);
      }} />显示全部版本</label>
      <button type="button" autoFocus onClick={close}>关闭</button>
    </header>
    <form onSubmit={async event => {
      event.preventDefault();
      if (!version) return;
      setBusy(true);
      const mode = (event.nativeEvent as SubmitEvent).submitter?.getAttribute("value");
      try { await beforeRun(); await cases.run(activeChecked, version.version_id, mode === "full" ? "full" : "incremental"); }
      catch (err) { cases.reportActionError(err, "run"); }
      finally { setBusy(false); }
    }}>
      <label>批测版本 <select aria-label="批测版本" value={version?.version_id ?? ""} onChange={event => setVersionId(event.target.value)}>
        {versions.map(v => <option key={v.version_id} value={v.version_id}>{versionLabel(v)}</option>)}
      </select></label>
      <button type="submit" value="incremental" disabled={busy || !version || !activeChecked.length}>增量运行所选 Cases</button>
      <button type="submit" value="full" disabled={busy || !version || !activeChecked.length}>全量运行所选 Cases</button>
    </form>
    {!previewNodes.input && !previewNodes.output && <p className="hl-cases-preview-hint">
      尚未设置格位预览。关闭矩阵后，在画布上右键可运行节点，选择「标记为输入预览」或「标记为输出预览」。
    </p>}
    <CaseErrorBanner notice={cases.notice} onRetry={() => void cases.retrySync()} onDismiss={cases.dismissError} />
    {!versions.length && <p>工作流还没有快照。运行当前画布即可创建版本。</p>}
    <div className="hl-cases-grid-scroll" ref={scrollRoot}><table style={{ width: tableWidth }}>
      <colgroup><col className={expandedCasesColumn ? "hl-case-name-col-expanded" : "hl-case-name-col"} />{versions.map(v => <col key={v.version_id}
        className={v.version_id === expandedVersion ? "hl-case-version-col-expanded" : "hl-case-version-col"} />)}</colgroup>
      <thead><tr><th scope="col">Cases</th>{versions.map(v => <th scope="col" key={v.version_id} title={v.version_id}>
        {v.snapshot_id ? <button className="hl-case-version-link" type="button" title={versionLabel(v)} onClick={() => openSnapshot(v.snapshot_id!)}>{versionLabel(v)}</button> : versionLabel(v)}
        <button type="button" aria-label={`${v.favorite ? "取消星标" : "星标"} ${v.version_id.slice(0, 8)}`}
          aria-pressed={v.favorite} onClick={() => void cases.starVersion(v)}>{v.favorite ? "★" : "☆"}</button>
      </th>)}</tr></thead>
      <tbody key={gridKey}>{cases.data.cases.map(row => {
        const latest = latestByCase.get(row.case_id);
        const latestSid = latest?.snapshot_id ?? null;
        const latestVersionId = latest?.version_id ?? "";
        return <tr key={row.case_id}>
        <th scope="row" className="hl-case-name-cell" data-case-state={latest?.state ?? "empty"}>
          <CaseCellPreviews
            key={JSON.stringify([latestVersionId, latestSid, latest?.state, previewNodes.input])}
            workflowId={workflowId} caseId={row.case_id} versionId={latestVersionId} snapshotId={latestSid}
            nodes={inputPreviewNodes} scrollRoot={scrollRoot} expanded={expanded} onExpand={setExpanded}
            computeNodesById={computeNodesById}
            header={<label className="hl-case-row-name" title={row.name}>
              <input type="checkbox" checked={checked.includes(row.case_id)}
                aria-label={`选择 ${row.name} 批测`} onChange={event => setChecked(previous =>
                  event.target.checked ? [...previous, row.case_id] : previous.filter(id => id !== row.case_id))} />
              <span>{row.name}</span>
            </label>} />
        </th>
        {versions.map(v => {
          const [attempt, ...history] = cells.get(JSON.stringify([row.case_id, v.version_id])) ?? [];
          const result = attempt?.snapshot_id ? attempt : attempt?.target_node_id && !attempt.snapshot_published
            ? history.find(item => item.snapshot_id && attemptRevision(item) === attemptRevision(attempt))
            : undefined;
          const sid = result?.snapshot_id ?? null;
          const status = attempt ? attemptLabel(attempt) : "";
          const runStatus = result ? attemptLabel(result) : "";
          const historicalValues = attempt && (String(row.revision) !== attemptRevision(attempt) ||
            (row.case_id === cases.selected && cases.dirty));
          const hasFailure = Boolean(attempt?.error || attempt?.state === "failed");
          const showDetails = Boolean(
            hasFailure || (attempt && result !== attempt) || historicalValues || history.length > 0,
          );
          return <td key={v.version_id} title={attempt?.attempt_id} data-case-state={attempt?.state ?? "empty"}>
            <CaseCellPreviews
              key={JSON.stringify([v.version_id, sid, attempt?.state, previewNodes.output])}
              workflowId={workflowId} caseId={row.case_id} versionId={v.version_id} snapshotId={sid}
              nodes={outputPreviewNodes} scrollRoot={scrollRoot} expanded={expanded} onExpand={setExpanded}
              computeNodesById={computeNodesById}
              header={sid ? <button type="button" className="hl-icon-button hl-button--ghost"
                aria-label={`查看 Run · ${runStatus}`} title={`查看 Run · ${runStatus}`} onClick={() => openSnapshot(sid)}>
                <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.3" aria-hidden="true">
                  <circle cx="8" cy="8" r="5.5" /><path d="M8 4.5v4l2.5 1.5" strokeLinecap="round" />
                </svg>
              </button> : undefined}
              details={showDetails ?
                <details className="hl-case-cell-details" data-error={hasFailure || undefined}>
                  <summary className="hl-icon-button hl-button--ghost"
                    title={attempt?.error ? `运行失败：${attempt.error}` : status ? `查看运行详情 · ${status}` : "查看运行详情"}
                    aria-label={hasFailure ? `查看运行失败详情 · ${status}` : "查看运行详情"}>⋯</summary>
                  <div className="hl-case-cell-message">
                    {status && <small>{status}</small>}
                    {attempt?.error && <small>{attempt.error}</small>}
                    {historicalValues && <small>冻结变量值与当前 Case 不同</small>}
                    {!!history.length && <small>较早尝试（{history.length}）</small>}
                    {history.map(item => <div key={item.attempt_id} title={item.error ?? item.attempt_id}>
                      {item.snapshot_id ? <button type="button" onClick={() => openSnapshot(item.snapshot_id!)}>
                        {attemptLabel(item)} · {item.attempt_id.slice(0, 8)}
                      </button> : `${attemptLabel(item)} · ${item.attempt_id.slice(0, 8)}`}
                    </div>)}
                  </div>
                </details> : undefined} />
          </td>;
        })}
      </tr>;
      })}</tbody>
    </table></div>
  </dialog>, document.body);
}

function attemptLabel(attempt: Attempt) {
  return formatCaseAttemptLabel(attempt, labels);
}

function versionLabel(version: Version) {
  return `${version.favorite ? "★ " : ""}${version.note || new Date(version.created_ts * 1000).toLocaleString()} · ${version.version_id.slice(0, 8)}`;
}
