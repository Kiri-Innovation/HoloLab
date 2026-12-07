import { useEffect, useSyncExternalStore } from "react";
import { flopsBackendWaitAvailable } from "../flops";
import { useCanvasContext } from "./CanvasContext";
import {
  isRealJobId,
  isWatchableJobState,
  watchResultManager,
  type WatchResultManager,
} from "./watchResultManager";

export interface WatchResultButtonProps {
  graphNodeId: string;
  displayName: string;
  algorithmName: string;
  algorithmVersion: string;
  state?: string;
  jobId?: string;
  snapshotId?: string | null;
  computeNodeId?: string | null;
  /** Optional injection for isolated tests. */
  manager?: WatchResultManager;
}

const IDLE_SNAPSHOT = Object.freeze({ status: "idle" as const });

/** Top-right icon button on running node cards that authorizes a backend-mode
 * CoBrowser wait and hands the one-time claim to HoloLab's backend so renewal
 * and terminal reporting continue even after the browser tab closes. */
export function WatchResultButton({
  graphNodeId,
  displayName,
  algorithmName,
  algorithmVersion,
  state,
  jobId,
  snapshotId = null,
  computeNodeId = null,
  manager = watchResultManager,
}: WatchResultButtonProps) {
  const { workflow_id: workflowId, workflow_name: workflowName } =
    useCanvasContext();
  const available = flopsBackendWaitAvailable();
  const hasRealJobId = isRealJobId(jobId);
  const watchable = isWatchableJobState(state);

  const watch = useSyncExternalStore(
    manager.subscribe,
    () => (hasRealJobId ? manager.getSnapshot(jobId) : IDLE_SNAPSHOT),
    () => IDLE_SNAPSHOT,
  );

  // Hydrate existing backend waits so refreshed/secondary tabs show watching
  // state immediately and prevent duplicate authorization prompts.
  useEffect(() => {
    if (available && watchable && hasRealJobId) {
      void manager.syncJob(jobId);
    }
  }, [available, hasRealJobId, jobId, manager, watchable]);

  if (!available || !watchable) {
    return null;
  }

  const busy = watch.status === "requesting" || watch.status === "registering";
  const active = watch.status === "watching";
  const inert = !hasRealJobId || busy || active;

  const tooltip = !hasRealJobId
    ? "Watch for result · waiting for job info"
    : watch.status === "requesting"
      ? "Watch for result · waiting for confirmation"
      : watch.status === "registering"
        ? "Watch for result · registering on backend"
        : active
          ? "Watch for result · watching"
          : "Watch for result";

  const onClick = (e: React.MouseEvent<HTMLButtonElement>) => {
    e.stopPropagation();
    if (inert || !hasRealJobId || !state) return;
    void manager.startWatch({
      jobId,
      graphNodeId,
      displayName,
      algorithmName,
      algorithmVersion,
      workflowId,
      workflowName,
      snapshotId,
      computeNodeId,
      state,
    });
  };

  return (
    <button
      type="button"
      className={`hl-node-watch-control nodrag${active ? " hl-node-watch-control--active" : ""}`}
      data-hl-watch-result=""
      data-watch-state={watch.status}
      disabled={!hasRealJobId}
      aria-disabled={inert || undefined}
      aria-busy={busy || undefined}
      aria-pressed={active || undefined}
      aria-label={tooltip}
      data-tooltip={tooltip}
      onClick={onClick}
    >
      {busy ? (
        <span aria-hidden="true">…</span>
      ) : (
        <svg
          width="12"
          height="12"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth="2.1"
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
          focusable="false"
        >
          <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12Z" />
          <circle cx="12" cy="12" r="3" />
        </svg>
      )}
    </button>
  );
}
