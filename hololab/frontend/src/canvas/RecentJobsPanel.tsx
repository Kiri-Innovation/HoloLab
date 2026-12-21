// Compact recent-jobs list. Sits under the NodeInspector at the bottom of
// the layout. Clicking a row selects the corresponding canvas node so the
// user can jump from a runtime event to the node that produced it; the
// dedicated "view log" icon on the row opens the log viewer so a red dot
// no longer means "guess what went wrong". See JobLogModal.tsx.

import { useEffect, useMemo, useRef, useState } from "react";
import { cancelAllJobs, cancelJob } from "../api";
import type { NodeRuntime } from "./AlgorithmNode";
import { JobStateMarker } from "../ui/JobStateMarker";
import { CopyRefButton } from "./CopyRefButton";
import { JobLogModal } from "./JobLogModal";
import { ScopeFilter, type PanelScope } from "./ScopeFilter";
import "./recent-jobs.css";

export interface RecentJobRow {
  job_id: string;
  snapshot_id?: string | null;
  case_id?: string | null;
  algorithm_name: string;
  algorithm_version: string;
  state: string;
  graph_node_id: string | null;
  progress?: { current: number; total: number } | null;
  updated_ts: number;
  created_ts: number;
  started_ts?: number | null;
  // Fan-out linkage: shard rows carry these; parent + regular jobs leave
  // them null. Grouping uses ``parent_job_id`` to collapse a parent and
  // its shards into a single Recent Jobs entry.
  parent_job_id?: string | null;
  shard_element_id?: string | null;
  // Set on the fan-out *parent* row — the planned shard count fixed at
  // fan-out start. Panel prefers this over ``shards.length`` so ``×N``
  // and ``n/N`` show the planned total (e.g. ×100) from the first frame
  // instead of drifting up as lazily-created shard rows arrive.
  expected_shards?: number | null;
  // Set on batched shards (batch_size > 1) — full element list this shard
  // covers. Panel sums lengths across done shards to render element-level
  // progress alongside the coalesced-shard fraction. NULL when
  // batch_size=1 (a single-element shard uses ``shard_element_id`` only).
  shard_element_ids?: string[] | null;
  fail_reason?: string | null;
}

export interface RecentJobsPanelProps {
  jobs: RecentJobRow[];
  onSelectGraphNode: (graphNodeId: string) => void;
  currentWorkflowId: string | null;
  scoped?: boolean;
  scope?: PanelScope;
  onScopeChange?: (next: PanelScope) => void;
  selectedCaseId?: string;
  selectedCaseName?: string;
  caseNames?: Readonly<Record<string, string>>;
  loading?: boolean;
}

function formatElapsed(start: number, end: number): string {
  const secs = Math.max(0, Math.round(end - start));
  if (secs < 60) return `${secs}s`;
  if (secs < 3600) return `${Math.round(secs / 60)}m`;
  return `${Math.round(secs / 3600)}h`;
}

function elapsedFor(j: RecentJobRow, now: number): string {
  const isRunning = j.state === "running";
  // Use started_ts (new field) when available; fall back to created_ts so
  // old rows loaded before a gateway restart still tick immediately.
  const start = j.started_ts ?? j.created_ts;
  return formatElapsed(start, isRunning ? now : j.updated_ts);
}

// Fan-out grouping. Two shapes:
//   * "single" — a stand-alone regular job. Rendered as one flat row.
//   * "group"  — a parent + its shards. Rendered collapsed by default;
//                click the caret to reveal the shard rows underneath.
type SingleEntry = { kind: "single"; job: RecentJobRow };
type GroupEntry = {
  kind: "group";
  parent: RecentJobRow;
  shards: RecentJobRow[];
  // ``sortTs`` drives interleaving with single rows; we key on the
  // parent's created_ts so a fan-out sits in the timeline where it was
  // dispatched (matches the raw list's ordering intuition).
  sortTs: number;
};
type Entry = SingleEntry | GroupEntry;

const IN_FLIGHT = new Set(["running", "assigned", "pending"]);
const TERMINAL = new Set(["done", "failed", "cancelled", "interrupted"]);

// States a stop button can act on. Superset of ``IN_FLIGHT`` by one:
// ``orphaned`` is a live job whose WS session dropped but whose
// subprocess may still be running on the node — cancelling it is still
// legal and matches the gateway's ``_LIVE_JOB_STATES``.
const STOPPABLE = new Set(["running", "assigned", "pending", "orphaned"]);

// Same aggregation rule as ``aggregateJobsToRuntime`` (canvas node
// status): only a genuinely running shard reads as "running"; assigned
// and pending shards remain waiting. A running shard still beats failed so
// a fresh fan-out with a couple of early failures does not look terminal.
// Kept local because the shape here is RecentJobRow[] rather than
// SnapshotJob[]; extracting a shared helper would force both files to
// depend on a union type they otherwise don't need. If a third caller
// shows up, promote to a shared utility.
function hasShardExecutionStarted(
  job: Pick<RecentJobRow, "state" | "started_ts" | "progress">,
): boolean {
  return (
    job.state === "running" ||
    job.state === "done" ||
    (job.started_ts != null && Number.isFinite(job.started_ts) && job.started_ts > 0) ||
    (job.progress != null && job.progress.current > 0)
  );
}

export function aggregateGroupState(parent: RecentJobRow, shards: RecentJobRow[]): string {
  const all = [parent, ...shards];
  let hasFailed = false;
  let hasRunning = false;
  let hasAssigned = false;
  let hasPending = false;
  let hasStartedExecution = false;
  let firstNonDone: string | null = null;
  let allDone = true;
  for (const j of all) {
    if (j.state !== "done") allDone = false;
    if (j.state === "failed") hasFailed = true;
    if (j.state !== "done" && firstNonDone === null) firstNonDone = j.state;
  }
  for (const shard of shards) {
    if (shard.state === "running") hasRunning = true;
    else if (shard.state === "assigned") hasAssigned = true;
    else if (shard.state === "pending") hasPending = true;
    if (hasShardExecutionStarted(shard)) hasStartedExecution = true;
  }
  // A regular job is its own execution row; a fan-out parent is only a
  // coordinator, so its RUNNING transition is not proof that a shard has
  // started the algorithm process.
  if (!parent.expected_shards) {
    hasRunning ||= parent.state === "running";
    hasAssigned ||= parent.state === "assigned";
    hasPending ||= parent.state === "pending";
    if (hasShardExecutionStarted(parent)) hasStartedExecution = true;
  }
  if (hasRunning || hasAssigned || hasPending) {
    // Parent-terminal guard — mirror of
    // ``canvas/nodeRuntime.ts:aggregateStates``. If the fan-out
    // coordinator has finalised the "in-flight" shards are stranded;
    // returning ``running`` here would let ``groupElapsed`` tick
    // against ``now`` forever. 2026-09-26 tri incident: parent FAILED
    // at t+8m47s with 5 shards stranded PENDING, the panel row read
    // "1h 24m" and rising until refresh.
    if (TERMINAL.has(parent.state)) return parent.state;
    if (parent.state === "orphaned" && !hasRunning) return "orphaned";
    // Mirror ``aggregateStates``: once shard execution has begun, keep
    // ``running`` across inter-shard handoffs so progress updates do not
    // flash the group marker back to the waiting spinner.
    if (hasRunning || hasStartedExecution) return "running";
    return hasAssigned ? "assigned" : "pending";
  }
  if (parent.expected_shards && !TERMINAL.has(parent.state)) {
    if (parent.state === "orphaned") return "orphaned";
    return hasStartedExecution ? "running" : "pending";
  }
  if (hasFailed) return "failed";
  if (allDone) return "done";
  return firstNonDone ?? "done";
}

// Total wall-clock time of a fan-out: earliest start → last shard's
// finish (or ``now`` if any shard is still running). Parent's
// ``started_ts`` is usually the earliest but we take the min for
// robustness against out-of-order shard startups.
function groupElapsed(
  parent: RecentJobRow,
  shards: RecentJobRow[],
  state: string,
  now: number,
): string {
  const all = [parent, ...shards];
  let earliest = Infinity;
  for (const j of all) {
    const s = j.started_ts ?? j.created_ts;
    if (s < earliest) earliest = s;
  }
  if (!isFinite(earliest)) return "";
  const running = state === "running";
  if (running) return formatElapsed(earliest, now);
  // Terminal — latest ``updated_ts`` across the whole group is when the
  // last shard finished.
  let latest = 0;
  for (const j of all) if (j.updated_ts > latest) latest = j.updated_ts;
  return formatElapsed(earliest, latest);
}

function buildEntries(rows: RecentJobRow[]): Entry[] {
  // Bucket shards by parent_job_id; parents (and regular jobs) go into
  // a lookup map so we can pair them up in one pass.
  const parents = new Map<string, RecentJobRow>();
  const shardsByParent = new Map<string, RecentJobRow[]>();
  const regulars: RecentJobRow[] = [];
  for (const j of rows) {
    if (j.parent_job_id) {
      const b = shardsByParent.get(j.parent_job_id);
      if (b) b.push(j);
      else shardsByParent.set(j.parent_job_id, [j]);
    } else {
      parents.set(j.job_id, j);
    }
  }
  // Any row with shards attached is a group; anything else is single.
  // A parentless orphan shard (shouldn't happen in practice) falls
  // through as a single row so we don't drop it silently.
  const entries: Entry[] = [];
  const groupedParentIds = new Set<string>();
  for (const [parentId, shards] of shardsByParent) {
    const parent = parents.get(parentId);
    if (!parent) {
      // Parent fell outside the API fetch window (e.g. limit=200 but many
      // other jobs pushed it out). Synthesise a lightweight placeholder so
      // the shards still collapse under a single row rather than flooding
      // the flat list. job_id is the real parent ID so stop / log calls
      // route correctly to the actual DB row.
      if (shards.length === 0) continue;
      const anyS = shards[0];
      // Match the "in-flight beats failed" priority used everywhere
      // else in the aggregator (see aggregateGroupState above): a fresh
      // fan-out with some early failures + still-running shards reads
      // as "running", not "failed", so a busy synthetic parent row
      // doesn't panic the user with red while shards are still ticking.
      let hasFailed = false;
      let hasInFlight = false;
      for (const s of shards) {
        if (s.state === "failed") hasFailed = true;
        else if (IN_FLIGHT.has(s.state)) hasInFlight = true;
      }
      const synthState = hasInFlight
        ? "running"
        : hasFailed
          ? "failed"
          : "done";
      const minTs = shards.reduce((m, s) => Math.min(m, s.created_ts), Infinity);
      const maxTs = shards.reduce((m, s) => Math.max(m, s.updated_ts), 0);
      const synthetic: RecentJobRow = {
        job_id: parentId,
        snapshot_id: anyS.snapshot_id ?? null,
        case_id: anyS.case_id ?? null,
        algorithm_name: anyS.algorithm_name,
        algorithm_version: anyS.algorithm_version,
        state: synthState,
        graph_node_id: anyS.graph_node_id,
        progress: null,
        created_ts: minTs - 0.001,
        updated_ts: maxTs,
        fail_reason: null,
        expected_shards: null,
        shard_element_ids: null,
      };
      entries.push({ kind: "group", parent: synthetic, shards, sortTs: minTs - 0.001 });
      continue;
    }
    groupedParentIds.add(parentId);
    // Sort shards by shard_element_id when set (stable, human-friendly);
    // fall back to created_ts.
    shards.sort((a, b) => {
      if (a.shard_element_id && b.shard_element_id) {
        return a.shard_element_id.localeCompare(b.shard_element_id);
      }
      return a.created_ts - b.created_ts;
    });
    entries.push({
      kind: "group",
      parent,
      shards,
      sortTs: parent.created_ts,
    });
  }
  for (const p of parents.values()) {
    if (groupedParentIds.has(p.job_id)) continue;
    regulars.push(p);
  }
  for (const r of regulars) entries.push({ kind: "single", job: r });
  // Newest first, matching the raw list order the panel already uses.
  entries.sort((a, b) => {
    const at = a.kind === "single" ? a.job.created_ts : a.sortTs;
    const bt = b.kind === "single" ? b.job.created_ts : b.sortTs;
    return bt - at;
  });
  return entries;
}

const SHARDS_INITIAL_LIMIT = 5;

// Count of jobs (parent + shards flattened) whose state is in ``STOPPABLE``
// across the currently-visible ``Entry[]``. Drives whether the "stop all"
// affordance surfaces at all — the header stays clean at rest.
function countStoppable(entries: Entry[]): number {
  let n = 0;
  for (const e of entries) {
    if (e.kind === "single") {
      if (STOPPABLE.has(e.job.state)) n++;
      continue;
    }
    if (STOPPABLE.has(e.parent.state)) n++;
    for (const s of e.shards) if (STOPPABLE.has(s.state)) n++;
  }
  return n;
}

export function RecentJobsPanel({
  jobs,
  onSelectGraphNode,
  currentWorkflowId,
  scoped = false,
  scope = "all",
  onScopeChange,
  selectedCaseId,
  selectedCaseName,
  caseNames,
  loading = false,
}: RecentJobsPanelProps) {
  const activeCaseName =
    selectedCaseName ?? (selectedCaseId ? caseNames?.[selectedCaseId] ?? selectedCaseId : undefined);
  const showCaseBadges = Boolean(currentWorkflowId && onScopeChange && scope === "all");
  // Scope to the currently-loaded workflow when one is selected; otherwise
  // just show the newest handful across everything. Memoised so the
  // stable reference lets the auto-expand effect fire only on real changes.
  // Cap by ENTRY count after grouping (25 entries), not by raw row count —
  // otherwise a fan-out with 21 shards would eat the whole panel budget
  // even though it collapses to a single row.
  const allEntries = useMemo(() => {
    const filtered = currentWorkflowId
      ? jobs.filter((j) => j.job_id && jobIsInWorkflow(j, currentWorkflowId))
      : jobs;
    return buildEntries(filtered);
  }, [jobs, currentWorkflowId]);
  const entries = useMemo(() => allEntries.slice(0, 25), [allEntries]);

  // Live clock — ticks every second while anything on-screen is running
  // (single rows OR any job inside a group). Interval tears down when
  // everything visible is terminal, so idle panels incur zero overhead.
  const [now, setNow] = useState(() => Date.now() / 1000);
  const hasRunning = entries.some((e) => {
    if (e.kind === "single") return e.job.state === "running";
    return (
      e.parent.state === "running" ||
      e.shards.some((s) => s.state === "running")
    );
  });
  const intervalRef = useRef<ReturnType<typeof setInterval> | null>(null);
  useEffect(() => {
    if (!hasRunning) {
      if (intervalRef.current !== null) {
        clearInterval(intervalRef.current);
        intervalRef.current = null;
      }
      return;
    }
    intervalRef.current = setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => {
      if (intervalRef.current !== null) {
        clearInterval(intervalRef.current);
        intervalRef.current = null;
      }
    };
  }, [hasRunning]);

  // Which group rows are currently expanded (keyed by parent job_id) and
  // whether the user opted to see "all N shards" beyond the initial cap.
  const [expandedGroups, setExpandedGroups] = useState<Set<string>>(
    () => new Set(),
  );
  const [expandedShardLists, setExpandedShardLists] = useState<Set<string>>(
    () => new Set(),
  );

  // Auto-expand groups that contain failed shards, once per group so a
  // manual collapse is not immediately undone. Runs whenever entries change.
  const autoExpandedRef = useRef<Set<string>>(new Set());
  useEffect(() => {
    setExpandedGroups((prev) => {
      let next = prev;
      for (const entry of entries) {
        if (entry.kind !== "group") continue;
        const pid = entry.parent.job_id;
        if (autoExpandedRef.current.has(pid)) continue;
        const hasFailed = entry.shards.some((s) => s.state === "failed");
        if (!hasFailed) continue;
        autoExpandedRef.current.add(pid);
        if (!next.has(pid)) {
          next = new Set(next);
          next.add(pid);
        }
      }
      return next;
    });
  }, [entries]);

  // Which job's log viewer is open. We keep the primer (algo name, state,
  // elapsed) alongside so the modal header renders before the /api/jobs/
  // roundtrip fills in fail_message.
  const [openLog, setOpenLog] = useState<{
    jobId: string;
    primer: {
      algorithm_name: string;
      algorithm_version: string;
      state: string;
      fail_reason: string | null;
      elapsed: string;
    };
  } | null>(null);

  // In-flight stop requests. The optimistic gateway transition + WS
  // ``job_update`` broadcast will typically flip the row to
  // ``cancelled`` inside a frame; the pending marker keeps the button
  // disabled during that window so an over-eager operator doesn't
  // double-fire (which the server would treat as idempotent anyway,
  // but a spinner-less flash reads as "did anything happen").
  const [pendingStops, setPendingStops] = useState<Set<string>>(
    () => new Set(),
  );
  // Danger-action confirm state for "stop all live jobs in view".
  const [stopAllConfirm, setStopAllConfirm] = useState<{
    count: number;
    running: boolean;
    error: string | null;
  } | null>(null);

  const liveCount = countStoppable(entries);

  const handleRequestStop = async (
    job: RecentJobRow,
    aggregateLabel?: string,
  ) => {
    if (pendingStops.has(job.job_id)) return;
    setPendingStops((prev) => {
      const next = new Set(prev);
      next.add(job.job_id);
      return next;
    });
    try {
      const result = await cancelJob(job.job_id);
      for (const shardId of result.cascaded) {
        setPendingStops((prev) => {
          const next = new Set(prev);
          next.add(shardId);
          return next;
        });
      }
    } catch (err) {
      // A cancel that reaches the server logs there. Client-side we
      // undo the pending marker so the button re-enables — the operator
      // sees the error dot back and can retry. Deliberately silent in
      // the UI: the button title already carried the affordance.
      console.warn("cancel failed", aggregateLabel ?? job.job_id, err);
      setPendingStops((prev) => {
        const next = new Set(prev);
        next.delete(job.job_id);
        return next;
      });
    }
  };

  const handleConfirmStopAll = async () => {
    if (!stopAllConfirm) return;
    setStopAllConfirm({ ...stopAllConfirm, running: true, error: null });
    try {
      if (scoped || currentWorkflowId) {
        const rootIds = new Set<string>();
        for (const entry of allEntries) {
          if (entry.kind === "single") {
            if (STOPPABLE.has(entry.job.state)) rootIds.add(entry.job.job_id);
          } else if (
            STOPPABLE.has(entry.parent.state) ||
            entry.shards.some((s) => STOPPABLE.has(s.state))
          ) {
            rootIds.add(entry.parent.job_id);
          }
        }
        await Promise.all(Array.from(rootIds).map((id) => cancelJob(id)));
      } else await cancelAllJobs();
      setStopAllConfirm(null);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setStopAllConfirm((prev) =>
        prev ? { ...prev, running: false, error: msg } : prev,
      );
    }
  };

  const showHeader = Boolean((currentWorkflowId && onScopeChange) || liveCount > 0);

  return (
    <div className="hl-recent-jobs"
      data-hl-jobs-scope={scope}
      data-hl-jobs-count={String(allEntries.length)}
      style={{
        overflow: "auto",
        height: "100%",
        fontSize: "var(--fs-sm)",
        color: "var(--text-body)",
      }}
    >
      {showHeader && (
        <div className="hl-jobs-heading">
          {currentWorkflowId && onScopeChange && (
            <ScopeFilter
              panel="jobs"
              scope={scope}
              onChange={onScopeChange}
              caseName={activeCaseName}
              caseAvailable={Boolean(selectedCaseId)}
              ariaLabel="Jobs 筛选范围"
            />
          )}
          {liveCount > 0 && (
            <button
              type="button"
              data-hl-stop-all=""
              onClick={() =>
                setStopAllConfirm({
                  count: liveCount,
                  running: false,
                  error: null,
                })
              }
              data-tooltip="停止全部任务" aria-label="停止全部任务" aria-description={`Stop all live jobs (${liveCount})`}
              style={{
                marginLeft: "auto",
                alignSelf: "center",
                display: "inline-flex",
                alignItems: "center",
                gap: 4,
                height: "var(--control-h-sm)",
                padding: "0 6px",
                fontSize: 10,
                fontWeight: 500,
                whiteSpace: "nowrap",
                color: "var(--error, #e05a5a)",
                background: "transparent",
                border: "1px solid var(--border)",
                borderRadius: "var(--radius-sm)",
                cursor: "pointer",
                transition:
                  "background var(--dur-fast) var(--ease), border-color var(--dur-fast) var(--ease)",
              }}
              onMouseEnter={(e) => {
                e.currentTarget.style.background = "var(--error-soft)";
                e.currentTarget.style.borderColor = "var(--error, #e05a5a)";
              }}
              onMouseLeave={(e) => {
                e.currentTarget.style.background = "transparent";
                e.currentTarget.style.borderColor = "var(--border)";
              }}
            >
              <svg
                width="8"
                height="8"
                viewBox="0 0 10 10"
                fill="currentColor"
                aria-hidden
              >
                <rect x="1" y="1" width="8" height="8" rx="1" />
              </svg>
              {liveCount}
            </button>
          )}
        </div>
      )}
      {loading && entries.length === 0 && (
        <div
          data-hl-jobs-loading=""
          style={{ padding: 16, color: "var(--text-subtle)", fontSize: "var(--fs-sm)" }}
        >
          Loading…
        </div>
      )}
      {!loading && entries.length === 0 && (
        scope === "case" && onScopeChange ? (
          <div
            data-hl-jobs-empty="case"
            style={{ padding: 16, color: "var(--text-subtle)", fontSize: "var(--fs-sm)" }}
          >
            <div>当前 Case{activeCaseName ? `（${activeCaseName}）` : ""}暂无任务。</div>
            <button
              type="button"
              className="hl-scope-empty-switch"
              onClick={() => onScopeChange("all")}
            >
              查看本工作流全部
            </button>
          </div>
        ) : (
          <div
            data-hl-jobs-empty={scope}
            style={{ padding: 16, color: "var(--text-subtle)", fontSize: "var(--fs-sm)" }}
          >
            No jobs yet.
          </div>
        )
      )}
      {entries.map((entry) => {
        if (entry.kind === "single") {
          return (
            <SingleJobRow
              key={entry.job.job_id}
              job={entry.job}
              now={now}
              onSelectGraphNode={onSelectGraphNode}
              onOpenLog={setOpenLog}
              onRequestStop={handleRequestStop}
              pending={pendingStops.has(entry.job.job_id)}
              showCaseBadge={showCaseBadges}
              caseNames={caseNames}
            />
          );
        }
        return (
          <GroupJobRow
            key={entry.parent.job_id}
            parent={entry.parent}
            shards={entry.shards}
            now={now}
            expanded={expandedGroups.has(entry.parent.job_id)}
            showAllShards={expandedShardLists.has(entry.parent.job_id)}
            onToggleExpand={() =>
              setExpandedGroups((prev) => {
                const next = new Set(prev);
                if (next.has(entry.parent.job_id)) next.delete(entry.parent.job_id);
                else next.add(entry.parent.job_id);
                return next;
              })
            }
            onShowAllShards={() =>
              setExpandedShardLists((prev) => {
                const next = new Set(prev);
                next.add(entry.parent.job_id);
                return next;
              })
            }
            onSelectGraphNode={onSelectGraphNode}
            onOpenLog={setOpenLog}
            onRequestStop={handleRequestStop}
            pendingIds={pendingStops}
            showCaseBadge={showCaseBadges}
            caseNames={caseNames}
          />
        );
      })}
      <JobLogModal
        jobId={openLog?.jobId ?? null}
        primer={openLog?.primer ?? null}
        onClose={() => setOpenLog(null)}
      />
      {stopAllConfirm && (
        <StopAllConfirmModal
          count={stopAllConfirm.count}
          scopeLabel={
            currentWorkflowId
              ? scope === "case"
                ? `当前 Case${activeCaseName ? `（${activeCaseName}）` : ""}`
                : "本工作流"
              : "全部"
          }
          running={stopAllConfirm.running}
          error={stopAllConfirm.error}
          onCancel={() => setStopAllConfirm(null)}
          onConfirm={handleConfirmStopAll}
        />
      )}
    </div>
  );
}

// Danger-action modal for "stop every live job". Mirrors the visual
// language of DeleteConfirmModal in RunsPanel (light-weight overlay,
// error-tone confirm button) so this reads as a first-class danger
// action without pulling that whole component in. ESC cancels while
// idle; clicking the backdrop cancels while idle.
function StopAllConfirmModal({
  count,
  scopeLabel = "全部",
  running,
  error,
  onCancel,
  onConfirm,
}: {
  count: number;
  scopeLabel?: string;
  running: boolean;
  error: string | null;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !running) onCancel();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onCancel, running]);

  return (
    <div
      data-hl-stop-all-modal=""
      style={{
        position: "fixed",
        inset: 0,
        background: "rgba(0, 0, 0, 0.72)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        zIndex: 10001,
      }}
      onClick={(e) => {
        if (e.target === e.currentTarget && !running) onCancel();
      }}
    >
      <div
        style={{
          background: "var(--bg-elevated, var(--surface-2, #1c1c1e))",
          border: "1px solid var(--border)",
          borderRadius: "var(--radius-md, 8px)",
          width: "min(420px, 92vw)",
          display: "flex",
          flexDirection: "column",
          boxShadow: "0 24px 64px rgba(0, 0, 0, 0.55)",
        }}
      >
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: 12,
            padding: "16px 20px 12px",
            borderBottom: "1px solid var(--border)",
          }}
        >
          <span
            style={{
              width: 8,
              height: 8,
              borderRadius: 2,
              background: "var(--error, #e05a5a)",
              flexShrink: 0,
            }}
          />
          <div style={{ flex: 1 }}>
            <div
              style={{
                fontWeight: 700,
                fontSize: "var(--fs-sm)",
                color: "var(--text)",
              }}
            >
              停止{scopeLabel}正在跑的 job
            </div>
            <div
              style={{
                fontSize: "var(--fs-xs)",
                color: "var(--text-muted)",
                marginTop: 2,
              }}
            >
              共 {count} 个：SIGTERM 之后 30 秒 SIGKILL，产物目录保留但会标为 incomplete。
            </div>
          </div>
        </div>
        {error && (
          <div
            style={{
              margin: "10px 20px 0",
              color: "var(--error)",
              fontSize: "var(--fs-xs)",
              background: "var(--error-soft)",
              padding: "8px 10px",
              borderRadius: "var(--radius-sm, 4px)",
            }}
          >
            {error}
          </div>
        )}
        <div
          style={{
            display: "flex",
            justifyContent: "flex-end",
            gap: 8,
            padding: "16px 20px",
            borderTop: "1px solid var(--border)",
          }}
        >
          <button
            type="button"
            data-hl-stop-all-cancel=""
            onClick={onCancel}
            disabled={running}
            style={{
              padding: "6px 14px",
              border: "1px solid var(--border)",
              borderRadius: "var(--radius-sm)",
              background: "var(--surface)",
              color: "var(--text)",
              fontSize: "var(--fs-xs)",
              fontWeight: 500,
              cursor: running ? "not-allowed" : "pointer",
              opacity: running ? 0.55 : 1,
            }}
          >
            取消
          </button>
          <button
            type="button"
            data-hl-stop-all-confirm=""
            onClick={onConfirm}
            disabled={running}
            style={{
              padding: "6px 14px",
              border: "1px solid var(--error, #e05a5a)",
              borderRadius: "var(--radius-sm)",
              background: "var(--error, #e05a5a)",
              color: "white",
              fontSize: "var(--fs-xs)",
              fontWeight: 600,
              cursor: running ? "not-allowed" : "pointer",
              opacity: running ? 0.55 : 1,
            }}
          >
            {running ? "停止中…" : `确认停止 ${count} 个`}
          </button>
        </div>
      </div>
    </div>
  );
}

// Compact icon button — opens the JobLogModal for one row. Sized to
// match CopyRefButton (var(--control-h-sm)) so the two sit as a pair
// at the row's tail. The icon is a simple three-line "document" glyph
// (SVG so it doesn't render as an emoji on any platform); no colour on
// idle, gentle brightening on hover so it doesn't fight the copy button.
function ViewLogButton({
  onClick,
  state,
}: {
  onClick: (e: React.MouseEvent) => void;
  state: string;
}) {
  const isTerminal =
    state === "done" ||
    state === "failed" ||
    state === "cancelled" ||
    state === "orphaned";
  return (
    <button
      type="button"
      onClick={onClick}
      data-tooltip={state === "failed" ? "查看失败日志" : "查看日志"} aria-description={
        isTerminal
          ? state === "failed"
            ? "view failure log"
            : "view log"
          : "view log (running)"
      }
      aria-label="View job log"
      data-hl-view-log=""
      style={{
        width: "var(--control-h-sm)",
        height: "var(--control-h-sm)",
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        border: "1px solid var(--border)",
        borderRadius: "var(--radius-sm)",
        background: "var(--surface)",
        color: "var(--text-muted)",
        cursor: "pointer",
        padding: 0,
        transition:
          "background var(--dur-fast) var(--ease), color var(--dur-fast) var(--ease)",
      }}
      onMouseEnter={(e) => {
        e.currentTarget.style.background = "var(--surface-hover)";
        e.currentTarget.style.color = "var(--text)";
      }}
      onMouseLeave={(e) => {
        e.currentTarget.style.background = "var(--surface)";
        e.currentTarget.style.color = "var(--text-muted)";
      }}
    >
      <svg
        width="12"
        height="12"
        viewBox="0 0 16 16"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.6"
        strokeLinecap="round"
        aria-hidden="true"
      >
        <path d="M3 3.5h10M3 8h10M3 12.5h6" />
      </svg>
    </button>
  );
}

// Icon button that cancels a running / assigned / pending / orphaned
// job. Same size + hover treatment as ViewLogButton so the two sit as
// visual siblings at the row tail. Terminal rows render a fixed-size
// placeholder (empty span) so the grid columns don't reflow when a job
// finishes — the log + copy buttons stay put.
function StopButton({
  onClick,
  disabled,
  title,
  danger,
}: {
  onClick: (e: React.MouseEvent) => void;
  disabled?: boolean;
  title?: string;
  danger?: boolean;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled}
      data-tooltip={disabled ? "正在停止" : "停止任务"} aria-description={title ?? "Stop this job"}
      aria-label="Stop job"
      data-hl-stop-job=""
      style={{
        width: "var(--control-h-sm)",
        height: "var(--control-h-sm)",
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        border: "1px solid var(--border)",
        borderRadius: "var(--radius-sm)",
        background: "var(--surface)",
        color: danger ? "var(--error, #e05a5a)" : "var(--text-muted)",
        cursor: disabled ? "not-allowed" : "pointer",
        padding: 0,
        opacity: disabled ? 0.55 : 1,
        transition:
          "background var(--dur-fast) var(--ease), color var(--dur-fast) var(--ease), border-color var(--dur-fast) var(--ease)",
      }}
      onMouseEnter={(e) => {
        if (disabled) return;
        e.currentTarget.style.background = "var(--error-soft)";
        e.currentTarget.style.color = "var(--error, #e05a5a)";
        e.currentTarget.style.borderColor = "var(--error, #e05a5a)";
      }}
      onMouseLeave={(e) => {
        e.currentTarget.style.background = "var(--surface)";
        e.currentTarget.style.color = danger
          ? "var(--error, #e05a5a)"
          : "var(--text-muted)";
        e.currentTarget.style.borderColor = "var(--border)";
      }}
    >
      {/* Solid square glyph — matches the "stop" idiom on media players
          and reads clearly at 10px even against a colour-shifted hover
          background. currentColor for two-theme support. */}
      <svg
        width="10"
        height="10"
        viewBox="0 0 10 10"
        fill="currentColor"
        aria-hidden="true"
      >
        <rect x="1" y="1" width="8" height="8" rx="1" />
      </svg>
    </button>
  );
}

// Fixed-size placeholder rendered where a StopButton would sit for
// terminal rows. Keeps the grid columns aligned so the tail-buttons
// don't shift as jobs finish.
function StopSlotPlaceholder() {
  return (
    <span
      aria-hidden
      style={{
        display: "inline-block",
        width: "var(--control-h-sm)",
        height: "var(--control-h-sm)",
      }}
    />
  );
}

// State + primer shape shared between the panel and row components.
type OpenLogState = {
  jobId: string;
  primer: {
    algorithm_name: string;
    algorithm_version: string;
    state: string;
    fail_reason: string | null;
    elapsed: string;
  };
} | null;
type SetOpenLog = React.Dispatch<React.SetStateAction<OpenLogState>>;

function JobAttributionBadge({
  caseId,
  caseNames,
}: {
  caseId?: string | null;
  caseNames?: Readonly<Record<string, string>>;
}) {
  if (caseId) {
    const label = caseNames?.[caseId] ?? caseId.slice(0, 8);
    return (
      <span
        className="hl-scope-badge hl-scope-badge--case hl-job-case-badge"
        data-hl-job-case-badge={caseId}
        title={`Case：${label}`}
      >
        {label}
      </span>
    );
  }
  return (
    <span
      className="hl-scope-badge hl-scope-badge--legacy hl-job-case-badge"
      data-hl-job-legacy=""
      title="无 Case 归属的历史任务"
    >
      无 Case
    </span>
  );
}

// One flat row — used for both stand-alone jobs and, indented, for a
// group's expanded shard rows. ``indent`` shifts the leading dot column
// so shard rows read as visually nested under their parent.
function SingleJobRow({
  job,
  now,
  onSelectGraphNode,
  onOpenLog,
  onRequestStop,
  pending,
  label,
  indent,
  showCaseBadge,
  caseNames,
}: {
  job: RecentJobRow;
  now: number;
  onSelectGraphNode: (graphNodeId: string) => void;
  onOpenLog: SetOpenLog;
  onRequestStop: (job: RecentJobRow, aggregateLabel?: string) => void;
  pending: boolean;
  label?: string;
  indent?: boolean;
  showCaseBadge?: boolean;
  caseNames?: Readonly<Record<string, string>>;
}) {
  return (
    <div
      className={`hl-job-row${indent ? " hl-job-row--shard" : ""}`}
      data-hl-job-row=""
      data-hl-job-id={job.job_id}
      data-hl-job-case-id={job.case_id ?? ""}
      onClick={() => job.graph_node_id && onSelectGraphNode(job.graph_node_id)}
      aria-description={job.job_id}
      onMouseEnter={(e) => {
        e.currentTarget.style.background = indent
          ? "var(--surface-hover)"
          : "var(--surface-hover)";
      }}
      onMouseLeave={(e) => {
        e.currentTarget.style.background = indent
          ? "var(--surface-2)"
          : "transparent";
      }}
    >
      <JobStateMarker state={job.state} />
      <div style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
        <strong style={{ color: "var(--text)", fontWeight: 600 }}>
          {label ?? job.algorithm_name}
        </strong>
        {!label && (
          <span
            style={{
              color: "var(--text-muted)",
              marginLeft: 5,
              fontFamily: "var(--font-mono)",
              fontSize: "var(--fs-xs)",
            }}
          >
            v{job.algorithm_version}
          </span>
        )}
        {!indent && showCaseBadge && (
          <JobAttributionBadge caseId={job.case_id} caseNames={caseNames} />
        )}
      </div>
      <div
        style={{
          color: "var(--text-muted)",
          fontFamily: "var(--font-mono)",
          fontSize: "var(--fs-xs)",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {job.progress && job.progress.total > 0
          ? `${job.progress.current}/${job.progress.total}`
          : ""}
      </div>
      <div
        style={{
          color: "var(--text-subtle)",
          fontSize: "var(--fs-xs)",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {elapsedFor(job, now)}
      </div>
      <div className="hl-job-actions">
        {STOPPABLE.has(job.state) ? (
          <StopButton
            onClick={(e) => {
              e.stopPropagation();
              onRequestStop(job);
            }}
            disabled={pending}
            title={pending ? "Stopping…" : `Stop ${job.algorithm_name}`}
          />
        ) : (
          <StopSlotPlaceholder />
        )}
        <ViewLogButton
          onClick={(e) => {
            e.stopPropagation();
            onOpenLog({
              jobId: job.job_id,
              primer: {
                algorithm_name: job.algorithm_name,
                algorithm_version: job.algorithm_version,
                state: job.state,
                fail_reason: job.fail_reason ?? null,
                elapsed: elapsedFor(job, now),
              },
            });
          }}
          state={job.state}
        />
        <CopyRefButton
          kind="job"
          id={job.job_id}
          comment={`${job.algorithm_name} · ${job.state}`}
          size="xs"
        />
      </div>
    </div>
  );
}

// Collapsed group summary: single row whose title is "``algo`` ×N" and
// whose elapsed cell shows the wall-clock time of the whole fan-out.
// Clicking the row toggles expansion; the caret is a passive indicator.
// The log button on the group row opens the *parent* job's log — the
// coordinator's stdout usually explains dispatch/fan-in behaviour.
function GroupJobRow({
  parent,
  shards,
  now,
  expanded,
  showAllShards,
  onToggleExpand,
  onShowAllShards,
  onSelectGraphNode,
  onOpenLog,
  onRequestStop,
  pendingIds,
  showCaseBadge,
  caseNames,
}: {
  parent: RecentJobRow;
  shards: RecentJobRow[];
  now: number;
  expanded: boolean;
  showAllShards: boolean;
  onToggleExpand: () => void;
  onShowAllShards: () => void;
  onSelectGraphNode: (graphNodeId: string) => void;
  onOpenLog: SetOpenLog;
  onRequestStop: (job: RecentJobRow, aggregateLabel?: string) => void;
  pendingIds: Set<string>;
  showCaseBadge?: boolean;
  caseNames?: Readonly<Record<string, string>>;
}) {
  const state = aggregateGroupState(parent, shards);
  const elapsed = groupElapsed(parent, shards, state, now);
  // Count only shards: parent coordinator is not an element of the array.
  // 100 shards → ×100  100/100, not ×101  101/101.
  const doneCount = shards.filter((s) => s.state === "done").length;
  const failedShardCount = shards.filter((s) => s.state === "failed").length;
  // Prefer the parent's planned shard count (``expected_shards``, set once
  // at fan-out start) over the row-count of already-created shards. Shards
  // are dispatched lazily — one at a time as the previous finishes — so
  // counting rows makes the denominator grow with progress (``×22 → ×23 →
  // … → ×101`` for a 100-shard fan-out). ``expected_shards`` freezes it
  // at 100 from the first frame. Falls back to ``shards.length`` for
  // rows loaded from a pre-V13 gateway.
  const total =
    parent.expected_shards != null && parent.expected_shards > 0
      ? parent.expected_shards
      : shards.length;
  // Element-level bookkeeping for batched fan-outs (batch_size > 1).
  // ``shard_element_ids`` is populated on each batched shard with the
  // full list it covers; batch=1 leaves it null. We detect batching
  // per-shard so mixed histories (a batch=1 job re-run at batch=8 in
  // the same workflow) still render honestly. When ``isBatched`` is
  // false the panel falls back to the pre-batching X/N + ×N display —
  // byte-identical to today, since ``elementsTotal == total`` when
  // every shard covers exactly one element.
  const elemPerShard = (s: RecentJobRow) =>
    s.shard_element_ids && s.shard_element_ids.length > 0
      ? s.shard_element_ids.length
      : 1;
  const isBatched = shards.some(
    (s) => s.shard_element_ids != null && s.shard_element_ids.length > 1,
  );
  const elementsDone = shards
    .filter((s) => s.state === "done")
    .reduce((sum, s) => sum + elemPerShard(s), 0);
  const elementsTotal = shards.reduce((sum, s) => sum + elemPerShard(s), 0);
  const visibleShards = showAllShards
    ? shards
    : shards.slice(0, SHARDS_INITIAL_LIMIT);
  const hiddenCount = shards.length - visibleShards.length;
  const groupStoppable = STOPPABLE.has(state);
  const parentPending = pendingIds.has(parent.job_id);
  // In the expanded view, failed shards float to the top so the operator
  // doesn't have to scroll past done rows to find the broken one.
  const visibleShardsOrdered =
    expanded && failedShardCount > 0
      ? [...visibleShards].sort((a, b) => {
          const af = a.state === "failed" ? 0 : 1;
          const bf = b.state === "failed" ? 0 : 1;
          return af - bf;
        })
      : visibleShards;

  return (
    <>
      <div
        className="hl-job-row"
        data-hl-job-row=""
        data-hl-job-group="true"
        data-hl-job-id={parent.job_id}
        data-hl-job-case-id={parent.case_id ?? ""}
        onClick={onToggleExpand}
        aria-description={parent.job_id}
        onMouseEnter={(e) => {
          e.currentTarget.style.background = "var(--surface-hover)";
        }}
        onMouseLeave={(e) => {
          e.currentTarget.style.background = "transparent";
        }}
      >
        <JobStateMarker state={state} />
        <div
          style={{
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
            display: "flex",
            alignItems: "center",
            gap: 6,
          }}
        >
          <span
            aria-hidden="true"
            style={{
              display: "inline-block",
              width: 10,
              color: "var(--text-muted)",
              fontSize: 10,
              transition: "transform var(--dur-fast) var(--ease)",
              transform: expanded ? "rotate(90deg)" : "rotate(0deg)",
            }}
          >
            ▸
          </span>
          <strong style={{ color: "var(--text)", fontWeight: 600 }}>
            {parent.algorithm_name}
          </strong>
          <span
            style={{
              color: "var(--text-muted)",
              fontFamily: "var(--font-mono)",
              fontSize: "var(--fs-xs)",
            }}
          >
            v{parent.algorithm_version}
          </span>
          <span
            style={{
              color: "var(--text-muted)",
              fontFamily: "var(--font-mono)",
              fontSize: "var(--fs-xs)",
              marginLeft: 2,
            }}
            title={
              isBatched
                ? `${elementsTotal} elements across ${total} batched shards`
                : undefined
            }
          >
            ×{isBatched ? elementsTotal : total}
          </span>
          {showCaseBadge && (
            <JobAttributionBadge caseId={parent.case_id} caseNames={caseNames} />
          )}
        </div>
        <div
          style={{
            color: "var(--text-muted)",
            fontFamily: "var(--font-mono)",
            fontSize: "var(--fs-xs)",
            fontVariantNumeric: "tabular-nums",
            whiteSpace: "nowrap",
          }}
          title={
            isBatched
              ? `${elementsDone}/${elementsTotal} elements · ${doneCount}/${total} batches`
              : undefined
          }
        >
          {isBatched
            ? `${elementsDone}/${elementsTotal} · ${doneCount}/${total}b`
            : `${doneCount}/${total}`}
          {!expanded && failedShardCount > 0 && (
            <span
              style={{ color: "var(--error, #e05a5a)", marginLeft: 4 }}
              title={`${failedShardCount} shard${failedShardCount > 1 ? "s" : ""} failed — click to expand`}
            >
              {`✗${failedShardCount}`}
            </span>
          )}
        </div>
        <div
          style={{
            color: "var(--text-subtle)",
            fontSize: "var(--fs-xs)",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {elapsed}
        </div>
        <div className="hl-job-actions">
          {groupStoppable ? (
            <StopButton
              onClick={(e) => {
                e.stopPropagation();
                onRequestStop(
                  parent,
                  `${parent.algorithm_name} ×${total}`,
                );
              }}
              disabled={parentPending}
              title={
                parentPending
                  ? "Stopping…"
                  : `Stop ${parent.algorithm_name} ×${total} (cascades to all live shards)`
              }
            />
          ) : (
            <StopSlotPlaceholder />
          )}
          <ViewLogButton
            onClick={(e) => {
              e.stopPropagation();
              onOpenLog({
                jobId: parent.job_id,
                primer: {
                  algorithm_name: parent.algorithm_name,
                  algorithm_version: parent.algorithm_version,
                  state,
                  fail_reason: parent.fail_reason ?? null,
                  elapsed,
                },
              });
            }}
            state={state}
          />
          <CopyRefButton
            kind="job"
            id={parent.job_id}
            comment={`${parent.algorithm_name} ×${total} · ${state}`}
            size="xs"
          />
        </div>
      </div>
      {expanded && (
        <>
          {visibleShardsOrdered.map((s) => (
            <SingleJobRow
              key={s.job_id}
              job={s}
              now={now}
              onSelectGraphNode={onSelectGraphNode}
              onOpenLog={onOpenLog}
              onRequestStop={onRequestStop}
              pending={pendingIds.has(s.job_id)}
              label={s.shard_element_id ?? s.job_id.slice(0, 8)}
              indent
            />
          ))}
          {hiddenCount > 0 && (
            <div
              onClick={onShowAllShards}
              style={{
                padding: "5px 14px 5px 34px",
                fontSize: "var(--fs-xs)",
                color: "var(--text-muted)",
                cursor: "pointer",
                background: "var(--surface-2)",
                borderBottom: "1px solid var(--border)",
              }}
              onMouseEnter={(e) => {
                e.currentTarget.style.color = "var(--text)";
              }}
              onMouseLeave={(e) => {
                e.currentTarget.style.color = "var(--text-muted)";
              }}
            >
              显示全部 {shards.length} 个 shard
            </div>
          )}
        </>
      )}
    </>
  );
}

// Small helper to make the intent explicit — jobs table doesn't carry a
// workflow_id shortcut on RecentJobRow so we look it up upstream.
export function jobIsInWorkflow(job: RecentJobRow, wid: string): boolean {
  // The App builds RecentJobRow instances by copying only the fields it
  // needs; workflow membership is filtered at that seam. This function
  // stays as a hook for future extension (e.g. filter by snapshot).
  return Boolean(job) && Boolean(wid);
}

// Utility for the toolbar summary. Kept next to the RecentJobsPanel so the
// state → colour mapping stays local to this file's mental model.
export interface RunSummary {
  total: number;
  running: number;
  done: number;
  failed: number;
  pending: number;
}

export function summarise(jobs: RecentJobRow[]): RunSummary {
  const s: RunSummary = { total: 0, running: 0, done: 0, failed: 0, pending: 0 };
  for (const j of jobs) {
    s.total++;
    if (j.state === "running") s.running++;
    else if (j.state === "done") s.done++;
    else if (j.state === "failed" || j.state === "cancelled" || j.state === "orphaned")
      s.failed++;
    else s.pending++; // pending / assigned
  }
  return s;
}

export type NodeRuntimeMap = Record<string, NodeRuntime>;
