import { reportRunningCommit } from "../runTiming";
import { PreviewFullscreenButton, usePreviewFullscreen } from "./PreviewFullscreen";
import { CapabilityContext } from "./EnvironmentChecks";
import { canonicalPackageName } from "../packageIdentity";
import { newId } from "../newId";
import { packCertification } from "./packCertification";
import { ImageCropEditor } from "./ImageCropEditor";
import { ComposeVideoEditor } from "./ComposeVideoEditor";
import { InlinePortCard, activeInlineValue } from "./CanvasInlineValues";
import { inputValueProblems } from "./inlineValues";
import { PinnedParameters } from "./PinnedParameters";
import { NODE_VIEWER_CLOSED, NODE_VIEWER_OPEN, NodePreviews, useNodePreviewSelection } from "./NodePreviews";
import { PreviewLoadPriorityContext } from "./previewLoadOrder";
import { PortHandle } from "./PortHandle";
// Custom xyflow node for one algorithm-pack instance.
//
// The node's shape is manifest-driven: inputs on the left, outputs on the
// right, each rendered as a coloured dot that carries the port's tags via
// dataset attributes. The App-level onConnect validator reads those tags to
// enforce tag compatibility at edge-drawing time.

import { useContext, useEffect, useLayoutEffect, useRef, useState } from "react";
import { NodeRunControl } from "./NodeRunControl";
import {
  NODE_RUN_ERROR_DURATION_MS,
  subscribeNodeRunError,
} from "./nodeRunErrors";
import { WatchResultButton } from "./WatchResultButton";
import { nodeStatus } from "./nodeStatus";
import { NodeProgressLine } from "./NodeProgressLine";
import { NodeCardHeader } from "./NodeCardHeader";
import { NodeCommentBanner } from "./NodeCommentBanner";
import { Position, useStore, type NodeProps } from "@xyflow/react";
import type {
  CatalogPack,
  ConditionalDecision,
  OutputPreviewSpec,
} from "../wire";
import { effectivePortArrayed, effectivePortDimLabels, firstTagColour } from "../tags";
import { useCanvasContext } from "./CanvasContext";
import { deviceRoute } from "./WorkflowDevices";
import type { NodeStaleness } from "./staleness";
import { NODE_CARD_BORDER, NODE_PREVIEW_CARD_WIDTH } from "./previewDimensions";
import { OpenArtifactLocationButton } from "./OpenArtifactLocationButton";
import type { LiveViewerFrame } from "./NodeViewerFrame";

// Snapshot of the latest job run for one blueprint node. Driven by WS
// ``job_update`` events keyed on ``graph_node_id`` in App.tsx.
export interface NodeRuntime {
  state: string; // "pending" | "assigned" | "running" | "done" | "failed" | "cancelled" | "orphaned"
  progress?: { current: number; total: number } | null;
  fail_reason?: string | null;
  job_id?: string;
  /** Assigned node/workflow let a running viewer address its conventional output dir. */
  node_id?: string | null;
  workflow_id?: string;
  // Aggregated timing across the newest generation's parent + shards.
  // ``started_ts`` = earliest start (falls back to created_ts per row).
  // ``updated_ts`` = latest update. Nullable so aggregator output for a
  // brand-new-and-unrun graph_node stays a plain state string.
  started_ts?: number | null;
  /** Execution start from Job rows, without the footer's creation-time fallback. */
  execution_started_ts?: number | null;
  updated_ts?: number | null;
  /** Snapshot that directly attributes the representative job. */
  snapshot_id?: string | null;
  /** Branch membership verdict delivered with this runtime, never inferred from UI timing. */
  historical_only?: boolean;
}

// One resolved shard preview — populated while an arrayed node's fanout is
// still in progress. Each done shard registers its own output_handles map
// keyed by port; App resolves each to a proxy_url. The drawer switches to
// partial mode (ArrayedPaginator ``partial={…}``) when the aggregate parent
// hasn't landed a target in ``previews`` yet but this array is non-empty.
export interface PreviewShard {
  element_id: string;
  handle_id: string;
  proxy_url: string;
  storage: "dir" | "file";
}

// One resolved preview target — the App fetches this via the /api/handles/{id}
// lookup after a done job_update carries an output_handles map. Kept on
// node data so re-renders don't re-fetch. See App.tsx for the flow.
export interface PreviewTarget {
  /** Run whose job association supplied this preview (not necessarily the newest run). */
  snapshot_id?: string | null;
  port_name: string;
  handle_id: string;
  // Compute node id that produced this handle. The Cobrowser "Open in
  // Cocoder" button reads the compute node's ``flops_executor_id``
  // (from the ``computeNodesById`` map on the enclosing
  // AlgorithmNodeData) to know which machine to target.
  node_id: string;
  proxy_url: string;
  storage: "dir" | "file";
  // Producing node's local absolute path. Fed straight into
  // ``window.flops.showDocument`` by the Cobrowser "Open in Cocoder"
  // button — a proxy URL wouldn't do because Cobrowser opens LOCAL
  // files. See docs/cobrowser-integration.md.
  absolute_path: string;
  // Mirrors HandleInfo.deleted_ts !== null. When true the on-disk
  // artifact was tombstoned; render the "cleaned" placeholder + Run
  // button instead of a <video>/<img> that would 404. See
  // docs/artifacts.md.
  deleted: boolean;
  // Runtime-resolved tag list from the gateway's handle book (i.e.
  // after ``tags_from`` propagation — a ``regroup.out`` handle wired
  // from an ``image`` source lands here as ``["image"]``, not the
  // manifest's raw ``["any"]``). Preview routing prefers this over the
  // static ``port.tags`` from the catalog so the viewer picked matches
  // the handle's actual data class, not its producing pack. Empty
  // array = handle carried no tags (shouldn't happen for real outputs
  // but tolerated).
  tags: string[];
  // Backend-resolved preview spec: pack's explicit ``preview:`` if any,
  // otherwise the tag-inferred default (``TAG_VIEWER_REGISTRY`` on the
  // gateway). Null when neither matched. Frontend uses this as the
  // single source of truth for drawer promotion — a generic port whose
  // catalog spec has ``preview: null`` still gets a viewer as long as
  // the runtime handle resolved a tag with a registered viewer.
  preview: OutputPreviewSpec | null;
  // Producing port's declared ``dim_labels`` (from the manifest as
  // returned by the backend, not the catalog's static value). Length
  // = arrayed depth. Prefer this over the catalog's ``dim_labels`` on
  // generic ports whose static value is placeholder strings
  // (``["", ""]``). Null when the backend didn't have a producing port.
  dim_labels: string[] | null;
  // Exact rectangular per-dim element counts, outer-first. Null for scalar /
  // file-storage or ragged trees; runtime_shape retains partial/range evidence.
  dim_sizes: number[] | null;
}

export interface AlgorithmNodeData extends Record<string, unknown> {
  assembly?: import("./assembly").AssemblyConfig;
  pack: CatalogPack;
  /** Per-node upstream blocker pushed by App's runtime-sync effect. */
  upstreamBlocker?: string;
  /** Read-only replacement contract reconstructed from graph port_types. */
  replacementBaseline?: CatalogPack;
  interface_snapshot?: import("./interfaceSnapshot").InterfaceSnapshot;
  /** Human-readable provenance when a historical contract is inferred. */
  replacementBasis?: string;
  /** Strict contracts compare every port; connection contracts prove only ports used by this graph. */
  replacementMode?: "strict" | "connections";
  arrayed_toggle?: boolean;
  device?: string;
  assigned_node_id: string | null;
  /** Draft node parameters, included in the CoBrowser reference snapshot. */
  local_params?: string[];
  param_bindings?: Record<string, string>;
  params?: Record<string, unknown>;
  port_values?: Record<string, unknown>;
  runtime?: NodeRuntime;
  // Resolved preview URLs for each output port that has a preview
  // declaration AND has produced a handle. Key is the output port name.
  previews?: Record<string, PreviewTarget>;
  /** Handle ids arrive with canvas-state; facts can enrich their type before
   * the lower-priority full preview metadata request completes. */
  outputHandleIds?: Record<string, string>;
  // Per-port list of shard previews, for arrayed nodes mid-fanout.
  // Populated as each shard completes; consumed by the drawer when the
  // aggregate target isn't in ``previews`` yet.
  previewShards?: Record<string, PreviewShard[]>;
  previewLoadingPorts?: Record<string, boolean>;
  /** Facts probe is asynchronous; this is informational, never an error. */
  previewFactsPendingPorts?: Record<string, boolean>;
  /** A facts probe can fail for a cleaned/unreadable artifact.  Keep this
   * separate from preview metadata errors: it must not masquerade as shape. */
  previewFactsFailedPorts?: Record<string, string>;
  /** Measured display facts from the first-paint batch.  Unlike full handle
   * metadata these are safe to paint while the preview body is still loading. */
  previewFacts?: Record<string, Record<string, unknown>>;
  previewLoadErrors?: Record<string, string>;
  /** Changes only when this node's result visualization is explicitly refreshed. */
  previewRefreshToken?: number;
  // Non-terminal files announced by the node runtime for pack-owned viewers.
  nodeViewerFrames?: Record<string, LiveViewerFrame[]>;
  // Frontend-only: which preview drawer is expanded, if any. The node
  // grows a slot below its body when set. ``null`` = collapsed.
  previewOpen?: string | null;
  // Cosmetic: optional plain-text comment displayed above the node card.
  comment?: string | null;
  // Optional per-node toggle. When supplied, the expand caret calls this
  // callback instead of dispatching PREVIEW_TOGGLE_EVENT — used by the
  // read-only snapshot canvas so its toggles stay local to that view
  // instead of leaking into App's draft-scoped preview state.
  onPreviewToggle?: (port_name: string | null) => void;
  // Read-only rendering — snapshot canvas sets this so the drawer's
  // "run this node" button doesn't show (dispatching from a frozen
  // past snapshot has no clean meaning; the user re-runs from the
  // draft). Draft canvas leaves it undefined.
  readOnly?: boolean;
  /** Snapshot-frozen pins; draft pins come from workflow context. */
  pinnedParams?: string[];
  // Result-staleness badge state — driven by canvas/staleness.ts against
  // the latest snapshot graph. ``null`` (or omitted) means fresh /
  // in-flight — the existing status dot already tells the story and no
  // amber badge is drawn. Only ever populated on the draft canvas; the
  // snapshot canvas leaves this undefined so history mode stays quiet.
  staleness?: NodeStaleness | null;
  /** True when this node is exclusively on an unselected IF branch for the active Case. */
  branchInactive?: boolean;
  /** Evaluated IF routing decision for ``@builtin/if`` nodes. */
  conditionalDecision?: ConditionalDecision | null;
}

// NOTE: ``workflow_id`` and ``computeNodesById`` are NOT on the node data.
// They live in ``CanvasContext`` because they're canvas-wide, not per-node —
// baking them into ``data`` caused xyflow's ``adoptUserNodes`` to re-init
// every node whenever a WS event refreshed compute nodes, occasionally
// clearing ``handleBounds`` mid-hydration and dropping edges.

// Flat, restrained palette. Same colours reused across the AlgorithmNode
// badge, the Jobs panel row, and the workflow-run summary counter so a
// glance across the UI is coherent.
export const STATE_COLOURS: Record<string, string> = {
  pending: "var(--status-pending)",
  assigned: "var(--status-assigned)",
  running: "var(--status-running)",
  done: "var(--status-done)",
  failed: "var(--status-failed)",
  cancelled: "var(--status-cancelled)",
  orphaned: "var(--status-orphaned)",
};

export function stateColour(state: string | undefined): string {
  return (state && STATE_COLOURS[state]) || "var(--status-pending)";
}

// Compact duration used in the node-card footer. Kept independent of
// RecentJobsPanel's ``formatElapsed`` so the two views can tune their
// resolution separately (panel = 1s/1m/1h buckets; card wants seconds
// distinguishable up to 60, minute+second between 1m and 60m). Truncates
// negatives to 0s so a clock-skew glitch never renders "-3s".
function formatCardDuration(startTs: number, endTs: number): string {
  const secs = Math.max(0, Math.round(endTs - startTs));
  if (secs < 60) return `${secs}s`;
  const mins = Math.floor(secs / 60);
  if (mins < 60) {
    const rem = secs % 60;
    return rem === 0 ? `${mins}m` : `${mins}m ${rem}s`;
  }
  const hrs = Math.floor(mins / 60);
  const rmin = mins % 60;
  return rmin === 0 ? `${hrs}h` : `${hrs}h ${rmin}m`;
}

// Coarse "X 分钟前 / X 小时前 / 刚刚" label for the footer's completion
// time. Deliberately vague past an hour: the operator cares about
// "recent" vs "hours ago" vs "yesterday", not minute-precision. All in
// zh-CN because the rest of the UI copy already is.
function formatRelativeTime(ts: number, now: number): string {
  const diff = Math.max(0, Math.round(now - ts));
  if (diff < 5) return "刚刚";
  if (diff < 60) return `${diff}秒前`;
  const mins = Math.floor(diff / 60);
  if (mins < 60) return `${mins}分钟前`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}小时前`;
  const days = Math.floor(hrs / 24);
  if (days < 30) return `${days}天前`;
  return "很久以前";
}

const IN_FLIGHT_STATES_FOR_TICK = new Set([
  "running",
  "assigned",
  "pending",
]);

/** Ticking wall-clock second-counter — only mounted while the node is
 *  in-flight so idle cards don't force a full-canvas re-render every
 *  second. Returns ``now`` in seconds (matches the backend timestamp
 *  domain used across the codebase). */
function useLiveNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!active) return;
    const id = window.setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => window.clearInterval(id);
  }, [active]);
  return now;
}

const DOT: React.CSSProperties = {
  borderRadius: "var(--radius-pill)",
};

// Applied on top of DOT for ports whose effective ``arrayed`` is true —
// a subtle "target" halo (surface-coloured inner ring + accent outer
// ring) so a glance at the canvas tells you which edges carry
// arrayed<T> vs scalar values. Reads cleanly against both light and
// dark themes because both ring colours come from CSS vars.
const ARRAYED_DOT_OVERLAY: React.CSSProperties = {
  boxShadow: "0 0 0 2px var(--surface-2), 0 0 0 3.5px var(--text-muted)",
};

// One I/O row — dot + name, sized so N inputs and M outputs each flow
// independently without cross-alignment.
const PORT_ROW: React.CSSProperties = {
  display: "flex",
  alignItems: "center",
  gap: 8,
  fontSize: "var(--fs-xs)",
  padding: "var(--space-1) 0",
  minHeight: 20,
  color: "var(--text-body)",
  lineHeight: "var(--lh-ui)",
};

const NODE_WIDTH = 220;

// Outer frame dimensions for ``arrayed_toggle`` nodes. The frame's job is
// to say "this node fans out over its array input" at a glance without
// stealing header real-estate from the pack name. Sides+bottom stay thin
// so the frame reads as a hairline; the top band is a full label row.
// Handles are pushed outward by (FRAME_INSET) so their centres sit on
// the frame's outer border rather than the inner card's. Kept as consts
// in one place so the CSS override below and the JSX layout can't drift.
const FRAME_PAD_SIDE = 5;
const FRAME_PAD_TOP = 20;
const FRAME_BORDER = 1;

// Toggle event — the App listens for it and updates its state, which flows
// back into node.data.previewOpen. Keeps AlgorithmNode a plain read-only
// renderer without needing a context or callback prop drilled through
// xyflow's nodeTypes registry.
export const PREVIEW_TOGGLE_EVENT = "hololab-preview-toggle";

export interface PreviewToggleDetail {
  graph_node_id: string;
  port_name: string | null; // null = close whatever's open
}

function dispatchToggle(graph_node_id: string, port_name: string | null): void {
  window.dispatchEvent(
    new CustomEvent<PreviewToggleDetail>(PREVIEW_TOGGLE_EVENT, {
      detail: { graph_node_id, port_name },
    }),
  );
}

// Same event-bridge pattern as PREVIEW_TOGGLE_EVENT — App listens and
// calls dispatchNode(workflow_id, graph_node_id). The event carries a
// resolver so the placeholder can await success/failure and show a
// local status without threading a callback prop through xyflow's
// nodeTypes registry. Only fires from the draft canvas — snapshot
// canvas sets ``readOnly`` so the button never renders.
export const RUN_NODE_EVENT = "hololab-run-node";

export interface RunNodeDetail {
  graph_node_id: string;
  optimistic_job_id: string;
  /**
   * ``performance.now()``-relative time of the original user input.  This
   * deliberately crosses the CustomEvent bridge: measuring only in App loses
   * time spent waiting for a busy main thread to deliver the click.
   */
  input_at: number;
  algorithm_name: string;
  algorithm_version: string;
  resolve: () => void;
  reject: (msg: string) => void;
  // Flipped to true by the App-level listener the moment it accepts the
  // event. Lets ``dispatchRunNode`` distinguish "no listener registered"
  // (App tree not mounted, or an unmount race) from "listener accepted
  // but the fetch is still in flight". Without it, a click before the
  // useEffect that registers ``onRun`` runs would leave the button
  // pinned in "…" forever because resolve/reject would never fire.
  handled?: boolean;
  onTimeout?: () => void;
  onPhase?: (phase: string) => void;
}

// Hard ceiling on how long we'll wait for the App-level listener to
// resolve/reject. Covers the "dispatchNode() promise never settles"
// deadlock — a hung fetch, an unresponsive gateway, or a listener that
// forgets to call the callbacks. 20s is generous vs. the P99 dispatch
// (<200ms) and short enough that a user staring at "…" gives up before
// this fires.
const DISPATCH_TIMEOUT_MS = 45_000;

export function dispatchRunNode(
  graph_node_id: string,
  onPhase?: (phase: string) => void,
  pack?: {name: string; version: string},
  inputAt = performance.now(),
): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    let settled = false;
    let timer: number | null = null;
    const settle = (fn: () => void) => {
      if (settled) return;
      settled = true;
      if (timer !== null) window.clearTimeout(timer);
      fn();
    };
    const detail: RunNodeDetail = {
      graph_node_id,
      optimistic_job_id: `pending:${graph_node_id}:${newId()}`,
      input_at: inputAt,
      algorithm_name: pack?.name ?? "启动中的任务",
      algorithm_version: pack?.version ?? "",
      resolve: () => settle(resolve),
      reject: (msg) => settle(() => reject(new Error(msg))),
      handled: false,
      onPhase,
    };
    timer = window.setTimeout(
      () => settle(() => {
        reject(new Error(`dispatch timed out after ${DISPATCH_TIMEOUT_MS / 1000}s`));
        detail.onTimeout?.();
      }),
      DISPATCH_TIMEOUT_MS,
    );
    window.dispatchEvent(new CustomEvent<RunNodeDetail>(RUN_NODE_EVENT, { detail }));
    // Synchronous window.dispatchEvent has already run every listener by
    // the time we get here. If none flipped ``handled`` the App-level
    // ``onRun`` isn't wired — better to surface that as a clear "reload
    // the page" error than leave the button spinning until the 20s
    // timeout fires.
    if (!detail.handled) {
      settle(() =>
        reject(new Error("no run handler registered — reload the page")),
      );
    }
  });
}

export function AlgorithmNode({ id, data, selected }: NodeProps) {
  const environment = useContext(CapabilityContext)[id];
  const {
    pack,
    assigned_node_id,
    device = "default",
    runtime,
    previews,
    onPreviewToggle,
    readOnly,
    staleness,
    arrayed_toggle,
  } = data as AlgorithmNodeData;
  const {
    workflow_id: canvasWorkflowId,
    computeNodesById,
    deviceBindings,
    packDisplayName,
    hydrating,
    upstreamBlockerByNode,
    casePreviewNodes,
    previewLoadRankByNodeId,
  } = useCanvasContext();
  const previewLoadPriority = previewLoadRankByNodeId?.get(id);
  const arrayedOn = Boolean(arrayed_toggle && pack.arrayable);
  const inputEntries = Object.entries(pack.inputs);
  const outputEntries = Object.entries(pack.outputs);
  const connectedInputs = useStore(s => JSON.stringify(s.edges.filter(e => e.target === id).map(e => e.targetHandle)));
  const wiredInputs: (string | null)[] = JSON.parse(connectedInputs);
  const missingInputs = inputValueProblems(pack.inputs, (data as AlgorithmNodeData).port_values ?? {}, wiredInputs, arrayedOn);
  const inputProblem = missingInputs.length ? `输入未就绪：${missingInputs.join("、")}。运行会被拒绝，请检查输入来源和值。` : undefined;
  const upstreamProblem = (data as AlgorithmNodeData).upstreamBlocker ?? upstreamBlockerByNode?.[id];
  const environmentProblem = environment?.status === "missing"
    ? "本地能力检查失败。处理环境问题后重新检查；当前配置不能启动新任务。"
    : undefined;
  const runBlockReason = inputProblem ?? upstreamProblem ?? environmentProblem;
  const runState = runtime?.state;
  const fullscreen = usePreviewFullscreen();
  const [showCropOutput, setShowCropOutput] = useState(false);
  const [showCompositionOutput, setShowCompositionOutput] = useState(false);
  const previewSelection = useNodePreviewSelection(data as AlgorithmNodeData);
  const { expandables, currentPreview, collapsibleNodeViewer, nodeViewerVisible } = previewSelection;
  const expanded = currentPreview?.name ?? null;
  const isComposition = canonicalPackageName(pack.name) === "kiri/compose-video";
  const isCrop = canonicalPackageName(pack.name) === "kiri/image-crop";
  const showFullscreen = (previewSelection.outputFullscreen || previewSelection.packFullscreen)
    && (!expanded || ((!isComposition || showCompositionOutput) && (!isCrop || showCropOutput)));
  const previewExpanded = collapsibleNodeViewer ? nodeViewerVisible : Boolean(expanded);
  const width =
    (nodeViewerVisible || expanded)
      ? NODE_PREVIEW_CARD_WIDTH
      : NODE_WIDTH;
  const runInFlight =
    runState === "pending" || runState === "assigned" || runState === "running";
  // Keep the verdict paired with its evidence while analysis refreshes. A
  // separately updated dispatch id cannot establish that this job is historical.
  const historicalOnly = Boolean(!readOnly && runtime?.historical_only);

  const [runClickPending, setRunClickPending] = useState(false);
  const [runErrorMsg, setRunErrorMsg] = useState<string | null>(null);
  const runErrorTimerRef = useRef<number | null>(null);
  // React state is committed after this click handler returns.  A ref closes
  // the small same-task window where a rapid double-click can observe the old
  // ``runClickPending === false`` twice.
  const runClickLock = useRef(false);
  const preClickJobId = useRef<string | undefined>(undefined);

  const clearRunError = () => {
    if (runErrorTimerRef.current !== null) {
      window.clearTimeout(runErrorTimerRef.current);
      runErrorTimerRef.current = null;
    }
    setRunErrorMsg(null);
  };

  const showTransientRunError = (msg: string) => {
    if (runErrorTimerRef.current !== null) {
      window.clearTimeout(runErrorTimerRef.current);
    }
    setRunErrorMsg(msg);
    // 8 s so longer Chinese preflight messages ("上游节点 ... 没有可用结果...")
    // stay long enough for a user to actually read and act on, then clear on
    // their own without lingering permanently on the canvas.
    runErrorTimerRef.current = window.setTimeout(() => {
      runErrorTimerRef.current = null;
      setRunErrorMsg(null);
    }, NODE_RUN_ERROR_DURATION_MS);
  };

  useEffect(() => {
    return () => {
      if (runErrorTimerRef.current !== null) {
        window.clearTimeout(runErrorTimerRef.current);
        runErrorTimerRef.current = null;
      }
    };
  }, []);

  useEffect(() => { if (!runBlockReason && runErrorMsg === inputProblem) clearRunError(); }, [runBlockReason, runErrorMsg, inputProblem]);
  useEffect(() => { if (runInFlight) clearRunError(); }, [runInFlight]);

  useEffect(() => {
    if (readOnly) return;
    return subscribeNodeRunError(
      id,
      canvasWorkflowId ?? null,
      (message) => {
        showTransientRunError(message);
      },
      () => {
        clearRunError();
      },
    );
  }, [id, canvasWorkflowId, readOnly]);

  const handleRunClick = async (inputAt?: number) => {
    if (runInFlight || runClickPending || runClickLock.current) return;
    if (runBlockReason) { showTransientRunError(runBlockReason); return; }
    runClickLock.current = true;
    preClickJobId.current = runtime?.job_id;
    setRunClickPending(true);
    // This is deliberately optimistic: the request is now owned by the
    // dispatcher, while a later failure clears it and shows the reason.
    clearRunError();
    try {
      await dispatchRunNode(id, undefined, pack, inputAt);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      showTransientRunError(msg);
    } finally {
      runClickLock.current = false;
      preClickJobId.current = undefined;
      setRunClickPending(false);
    }
  };
  // If a real backend WS update for a newly launched job already arrived while
  // the dispatch promise is still settling, show the real state immediately
  // instead of masking "running" behind the optimistic "assigned" click lock.
  const liveArrived = Boolean(
    runClickPending && runtime?.job_id && runtime.job_id !== preClickJobId.current && runInFlight,
  );
  const effectiveClickPending = runClickPending && !liveArrived;
  const displayedState = hydrating && !runtime ? "loading" : effectiveClickPending ? "assigned" : runState;
  const runColour = stateColour(effectiveClickPending ? "assigned" : runState);
  const jobId = runtime?.job_id;
  const snapshotId = runtime?.snapshot_id;
  const workflowId = runtime?.workflow_id;
  useLayoutEffect(() => {
    if (displayedState === "running" && !readOnly && jobId && snapshotId && workflowId) {
      reportRunningCommit({ workflowId, nodeId: id, snapshotId, jobId });
    }
  }, [displayedState, readOnly, id, jobId, snapshotId, workflowId]);

  const assignedComputeNode =
    assigned_node_id ? computeNodesById?.[assigned_node_id] ?? null : null;
  const route = deviceRoute(device, deviceBindings, assigned_node_id, computeNodesById, readOnly);
  const assignedLabel = `${device} · ${route.label}`;
  const progress = runtime?.state === "running" ? runtime.progress : null;
  const progressFill = progress && Number.isFinite(progress.total) && progress.total > 0
    && Number.isFinite(progress.current) && progress.current >= 0 && progress.current <= progress.total
    ? progress : null;
  const statusTitle = runtime?.fail_reason
    ? `${runState} · ${runtime.fail_reason}`
    : runState || "no run yet";
  // Subtle top-border tint on failed nodes so a glance at the canvas
  // shows which cards need attention without dedicating header space
  // to a text pill.
  const failedTint = runState === "failed";

  // Footer "跳转产物位置" affordance — jumps to the on-disk location of
  // this node's produced artifacts. Uses the FIRST output port that
  // resolved a PreviewTarget (i.e. persistently carries the last run's
  // handle, even in stale / mid-rerun states). Ports without artifacts
  // are skipped so the affordance never lies. Multi-output cases still
  // work per-port via the drawer's own Open-in-Cocoder buttons.
  const firstArtifactTarget = (() => {
    if (!previews) return null;
    for (const name of Object.keys(pack.outputs)) {
      const t = previews[name];
      if (t && !t.deleted) return t;
    }
    return null;
  })();
  const artifactComputeNode = firstArtifactTarget
    ? computeNodesById?.[firstArtifactTarget.node_id] ?? assignedComputeNode
    : null;
  const certification = packCertification(pack);
  const previewBadges = !readOnly && (casePreviewNodes?.input === id || casePreviewNodes?.output === id) && (
    <div className="hl-case-preview-badges">
      {casePreviewNodes.input === id && <span>输入预览</span>}
      {casePreviewNodes.output === id && <span>输出预览</span>}
    </div>
  );

  const branchInactive = Boolean((data as AlgorithmNodeData).branchInactive);
  const baseCardStatus = nodeStatus({
    environment,
    state: displayedState,
    stale: staleness,
    failReason: runtime?.fail_reason,
    upstreamBlocked: !!upstreamProblem,
    missingAlgorithm: pack.manifest_hash ? null : { name: pack.name, version: pack.version },
    missingInputs,
    readOnly,
  });
  const cardStatus = branchInactive
    ? {
        ...baseCardStatus,
        reason: `${baseCardStatus.reason}（当前 Case 未选中此 IF 分支，整图调度将跳过，可手动单跑）`,
      }
    : baseCardStatus;
  const card = (
    <div
      className="hololab-node"
      style={{
        width,
        background: "var(--surface-2)",
        border: `${NODE_CARD_BORDER}px solid ${selected ? "var(--accent)" : failedTint ? "var(--status-failed)" : "var(--border-strong)"}`,
        borderRadius: "var(--radius-md)",
        boxShadow: arrayedOn ? "none" : "var(--rf-node-shadow)",
        fontFamily: "var(--font-sans)",
        color: "var(--text-body)",
        position: "relative",
        opacity: !arrayedOn && branchInactive ? 0.45 : undefined,
        transition: "width 120ms ease-out, box-shadow var(--dur-fast) var(--ease), opacity var(--dur-fast) var(--ease)",
      }}
      data-hololab-node="algorithm"
      data-graph-node-id={id}
      data-state={displayedState || ""}
      data-preview-open={expanded || ""}
      data-hl-branch-inactive={branchInactive ? "true" : undefined}
    >
      {!arrayedOn && <NodeCommentBanner comment={(data as AlgorithmNodeData).comment} />}
      {/* HEADER — status dot + pack name (ellipsis) + action icons */}
      <NodeCardHeader id={id} name={pack.name} displayName={packDisplayName?.(pack.name) ?? pack.name} version={pack.version} device={assignedLabel}
        certification={certification}
        subtitle={pack.version ? `v${pack.version}` : ""}
        state={displayedState} status={cardStatus}
        actions={!readOnly && <>
          <WatchResultButton
            graphNodeId={id}
            displayName={packDisplayName?.(pack.name) ?? pack.name}
            algorithmName={pack.name}
            algorithmVersion={pack.version}
            state={runState}
            jobId={runtime?.job_id}
            snapshotId={runtime?.snapshot_id ?? null}
            computeNodeId={runtime?.node_id ?? assigned_node_id}
          />
          <NodeRunControl id={id} pending={runClickPending} state={runState} jobId={runtime?.job_id}
            stale={Boolean(runState) && staleness?.kind === "self_dirty"} blockedReason={runBlockReason} onRun={handleRunClick} />
        </>}>
        {runErrorMsg && !runBlockReason && (
          <div
            role="alert"
            data-node-run-error={id}
            style={{
              position: "absolute",
              top: "100%",
              right: "var(--space-2)",
              zIndex: 10,
              marginTop: 2,
              background: "var(--status-failed)",
              color: "#fff",
              fontSize: "var(--fs-xs)",
              lineHeight: 1.4,
              padding: "4px 8px",
              borderRadius: "var(--radius-sm)",
              boxShadow: "var(--shadow-1)",
              maxWidth: 280,
              wordBreak: "break-word",
              pointerEvents: "none",
            }}
          >
            {runErrorMsg}
          </div>
        )}
      </NodeCardHeader>

      {inputProblem && <button type="button" className="nodrag" data-hl-missing-inputs=""
        title={inputProblem} onClick={e => { e.stopPropagation(); setRunErrorMsg(inputProblem); }}
        style={{display: "block", width: "100%", height: "auto", whiteSpace: "normal", lineHeight: 1.5, border: 0, background: "transparent", color: "var(--status-failed)", padding: "6px 12px", fontSize: "var(--fs-xs)", textAlign: "left", overflowWrap: "anywhere"}}>
        输入未就绪：{missingInputs.join("、")}
        {runErrorMsg === inputProblem && <span style={{display: "block", marginTop: 4}}>运行会被拒绝，请检查输入来源和值。</span>}
      </button>}
      {/* BODY — inputs left column, outputs right column, independent stacks */}
      <div
        style={{
          display: "grid",
          gridTemplateColumns: "1fr 1fr",
          columnGap: "var(--space-2)",
          padding: "var(--space-2) var(--space-3)",
          minHeight: 24,
        }}
      >
        <div style={{ display: "flex", flexDirection: "column" }}>
          {inputEntries.map(([portName, spec]) => {
            const isArrayed = effectivePortArrayed(
              spec.arrayed,
              pack.arrayable,
              arrayed_toggle,
              spec.scalar,
            );
            const inline = activeInlineValue(spec, (data as AlgorithmNodeData).port_values, portName, wiredInputs.includes(portName), readOnly);
            return (
              <div key={`in-${portName}`} style={{ ...PORT_ROW, position: "relative", ...(inline != null ? {minHeight: 42} : {}) }}>
                {inline != null && <InlinePortCard id={id} name={portName} spec={spec} value={inline}
                  array={!!(isArrayed || spec.dim_labels?.length)} frozen={readOnly} />}
                <PortHandle
                  nodeId={id}
                  declared={{ tags: spec.tags, arrayed: isArrayed, dimLabels: effectivePortDimLabels(spec.arrayed, spec.dim_labels, pack.arrayable, arrayed_toggle, spec.scalar) }}
                  type="target"
                  issue={missingInputs.includes(portName) ? "输入缺失或值格式无效。运行会被拒绝，请检查输入来源和值。" : undefined}
                  position={Position.Left}
                  id={portName}
                  style={{
                    ...DOT,
                    background: !wiredInputs.includes(portName) ? "var(--surface-2)" : firstTagColour(spec.tags),
                    ...(isArrayed ? ARRAYED_DOT_OVERLAY : {}),
                    ...(missingInputs.includes(portName) ? {border: "2px solid var(--status-failed)", boxShadow: "0 0 0 2px var(--surface-2), 0 0 0 3px var(--status-failed)"} : {}),
                  }}
                  data-tags={spec.tags.join(",")}
                  data-required={spec.required ? "1" : "0"}
                  data-hl-arrayed-port={isArrayed ? "" : undefined}
                />
                <PortHandle asText nodeId={id} id={portName} type="target" position={Position.Left}
                  issue={missingInputs.includes(portName) ? "输入缺失或值格式无效。运行会被拒绝，请检查输入来源和值。" : undefined}
                  handleId={undefined}
                  declared={{ tags: spec.tags, arrayed: isArrayed, dimLabels: effectivePortDimLabels(spec.arrayed, spec.dim_labels, pack.arrayable, arrayed_toggle, spec.scalar) }}
                  style={{
                    color: spec.required
                      ? "var(--text-body)"
                      : "var(--text-subtle)",
                    fontFamily: "var(--font-mono)",
                    whiteSpace: "nowrap",
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    minWidth: 0,
                  }}
                >
                  {portName}
                  {!spec.required && (
                    <span style={{ color: "var(--text-subtle)" }}>?</span>
                  )}
                </PortHandle>
              </div>
            );
          })}
        </div>
        <div style={{ display: "flex", flexDirection: "column", alignItems: "flex-end" }}>
          {outputEntries.map(([portName, spec]) => {
            const isArrayed = effectivePortArrayed(
              spec.arrayed,
              pack.arrayable,
              arrayed_toggle,
            );
            return (
              <div
                key={`out-${portName}`}
                style={{ ...PORT_ROW, position: "relative", justifyContent: "flex-end" }}
              >
                <PortHandle asText nodeId={id} id={portName} type="source" position={Position.Right}
                  handleId={previews?.[portName]?.handle_id ?? (data as AlgorithmNodeData).outputHandleIds?.[portName]}
                  declared={{ tags: spec.tags, arrayed: isArrayed, dimLabels: effectivePortDimLabels(spec.arrayed, spec.dim_labels, pack.arrayable, arrayed_toggle) }}
                  style={{
                    color: "var(--text-body)",
                    fontFamily: "var(--font-mono)",
                    whiteSpace: "nowrap",
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    minWidth: 0,
                    textAlign: "right",
                  }}
                >
                  {portName}
                </PortHandle>
                <PortHandle
                  nodeId={id}
                  declared={{ tags: spec.tags, arrayed: isArrayed, dimLabels: effectivePortDimLabels(spec.arrayed, spec.dim_labels, pack.arrayable, arrayed_toggle) }}
                  type="source"
                  handleId={previews?.[portName]?.handle_id ?? (data as AlgorithmNodeData).outputHandleIds?.[portName]}
                  position={Position.Right}
                  id={portName}
                  style={{
                    ...DOT,
                    background: inputProblem ? "var(--text-subtle)" : firstTagColour(spec.tags),
                    ...(isArrayed ? ARRAYED_DOT_OVERLAY : {}),
                  }}
                  data-tags={spec.tags.join(",")}
                  data-hl-arrayed-port={isArrayed ? "" : undefined}
                />
              </div>
            );
          })}
        </div>
      </div>

      <PinnedParameters id={id} data={data as AlgorithmNodeData} wheelOwner="canvas" />

      {/* FOOTER — run result: elapsed + relative-time + progress + actions.
          Header carries identity (compute-node · version); footer is
          reserved for the latest run's outcome. */}
      <div
        data-hl-node-footer=""
        style={{
          padding: "var(--space-1)",
          paddingLeft: "var(--space-3)",
          borderTop: "1px solid var(--border-subtle)",
          position: "relative",
          background: "var(--surface)",
          borderRadius: "0 0 var(--radius-md) var(--radius-md)",
          display: "flex",
          alignItems: "center",
          gap: "var(--space-2)",
          fontSize: "var(--fs-micro)",
          color: "var(--text-muted)",
          fontFamily: "var(--font-mono)",
          minHeight: 20,
        }}
      >
        {progressFill && (
          <NodeProgressLine
            key={`${runtime?.job_id}:${runtime?.execution_started_ts}:${progressFill.total}`}
            current={progressFill.current}
            total={progressFill.total}
            startedAt={runtime?.execution_started_ts}
            formatDuration={formatCardDuration}
          />
        )}
        <div style={{ display: "flex", alignItems: "center", gap: "var(--space-1)", flex: 1, minWidth: 0 }}>
          <FooterRunSummary
            runtime={runtime}
            runColour={runColour}
            statusTitle={statusTitle}
            loading={hydrating && !runtime}
          />
          {historicalOnly && (
            <span
              data-hl-historical-branch-result=""
              data-tooltip="这是另一条运行分支的历史结果：可以查看，但当前运行不能把它作为上游输入。"
              style={{ color: "var(--warning)", whiteSpace: "nowrap", flexShrink: 0 }}
            >
              历史结果
            </span>
          )}
        </div>
        {/* Separate simultaneous focus/hover fills by half a spacing step (2px); retain 4px right inset and 8px to metadata. */}
        <div style={{ display: "flex", alignItems: "center", gap: "calc(var(--space-1) / 2)", flexShrink: 0 }}>
          {/* Collapsed-only per user's request ("在没展开的时候"). When the
              drawer is open, per-port Open-in-Cocoder buttons in the
              drawer header already cover this affordance. */}
          {!expanded && firstArtifactTarget && (
            <OpenArtifactLocationButton
              path={firstArtifactTarget.absolute_path}
              computeNode={artifactComputeNode}
            />
          )}
          {showFullscreen && <PreviewFullscreenButton fullscreen={fullscreen} />}
          {(collapsibleNodeViewer || expandables.length > 0) && (
            <button
              type="button"
              className="hl-icon-button hl-button--ghost hl-node-footer-action"
              aria-expanded={previewExpanded}
              aria-label={previewExpanded ? "收起预览" : "展开预览"}
              data-tooltip={previewExpanded ? "收起预览" : "展开预览"}
              onClick={(e) => {
                e.stopPropagation();
                const next = collapsibleNodeViewer
                  ? (nodeViewerVisible ? NODE_VIEWER_CLOSED : NODE_VIEWER_OPEN)
                  : (expanded ? null : expandables[0].name);
                if (onPreviewToggle) onPreviewToggle(next); else dispatchToggle(id, next);
              }}
              style={{ flexShrink: 0 }}
            >
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none"
                stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round"
                aria-hidden="true" focusable="false">
                <path d={previewExpanded ? "m6 15 6-6 6 6" : "m6 9 6 6 6-6"} />
              </svg>
            </button>
          )}
        </div>
      </div>

      {inputProblem && firstArtifactTarget && <div data-hl-historical-preview="" style={{padding: "6px 12px", fontSize: "var(--fs-xs)", color: "var(--text-muted)", overflowWrap: "anywhere"}}>
        历史运行产物 · 不代表当前配置可运行
      </div>}
      <PreviewLoadPriorityContext.Provider value={previewLoadPriority}>
        {isComposition && expanded ? <>
          <ComposeVideoEditor id={id} readOnly={readOnly} />
          <details className="nodrag" onToggle={e=>setShowCompositionOutput(e.currentTarget.open)} style={{padding:8,fontSize:"var(--fs-xs)"}}><summary>上次运行产物</summary>
            {showCompositionOutput && <NodePreviews data={data as AlgorithmNodeData} selection={previewSelection} fullscreen={fullscreen} onRun={runBlockReason ? undefined : () => dispatchRunNode(id)} />}
          </details>
        </> : isCrop && expanded ? <>
          <ImageCropEditor id={id} readOnly={readOnly} />
          <details className="nodrag" onToggle={e=>setShowCropOutput(e.currentTarget.open)} style={{padding:8,fontSize:"var(--fs-xs)"}}><summary>上次运行产物</summary>
            <NodePreviews data={data as AlgorithmNodeData} selection={previewSelection} fullscreen={fullscreen} fullscreenAvailable={showFullscreen} onRun={runBlockReason ? undefined : () => dispatchRunNode(id)} />
          </details>
        </> : <NodePreviews data={data as AlgorithmNodeData} selection={previewSelection} fullscreen={fullscreen} onRun={runBlockReason ? undefined : () => dispatchRunNode(id)} />}
      </PreviewLoadPriorityContext.Provider>
      {!arrayedOn && previewBadges}
    </div>
  );

  if (!arrayedOn) return card;

  // Arrayed nodes wear a thin outer frame with a top band labelling the
  // fan-out. Handles are pushed onto the frame's border via the
  // ``.hl-arrayed-frame`` CSS override in styles.css so the edges land
  // on the outermost visible edge rather than the inner card border.
  // xyflow measures the wrapper (frame + card), so TypedEdge's node-rect
  // avoidance automatically uses the enlarged bounds.
  const frameWidth = width + 2 * FRAME_PAD_SIDE + 2 * FRAME_BORDER;
  return (
    <div
      className="hl-arrayed-frame"
      data-hololab-node="algorithm-frame"
      style={{
        width: frameWidth,
        background: "var(--surface-alt)",
        border: `1px solid var(--border-subtle)`,
        borderRadius: "var(--radius-lg)",
        padding: `${FRAME_PAD_TOP}px ${FRAME_PAD_SIDE}px ${FRAME_PAD_SIDE}px`,
        position: "relative",
        boxShadow: "var(--rf-node-shadow)",
        fontFamily: "var(--font-sans)",
        color: "var(--text-body)",
        opacity: branchInactive ? 0.45 : undefined,
        transition: "width 120ms ease-out, opacity var(--dur-fast) var(--ease)",
      }}
    >
      <NodeCommentBanner comment={(data as AlgorithmNodeData).comment} />
      <div
        data-hl-arrayed-band=""
        title="arrayed — pack fans out over its array input"
        style={{
          position: "absolute",
          top: 0,
          left: 0,
          right: 0,
          height: FRAME_PAD_TOP,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          fontSize: "var(--fs-micro)",
          color: "var(--text-muted)",
          fontFamily: "var(--font-mono)",
          letterSpacing: "0.14em",
          textTransform: "uppercase",
          fontWeight: "var(--fw-semibold)",
          lineHeight: 1,
          pointerEvents: "none",
          userSelect: "none",
        }}
      >
        arrayed
      </div>
      {card}
      {previewBadges}
    </div>
  );
}

/** Footer's "what did the latest run do" summary. Left-aligned, flex-1
 *  so it consumes the space the compute-node label used to occupy. Four
 *  states drive four sentences:
 *
 *    * no runtime            → 未运行 (muted)
 *    * running               → 已跑 1m 26s (ticking, coloured by state)
 *    * pending / assigned    → the raw state word (waiting to start)
 *    * terminal (done/…/…)   → 1m 26s · 3 分钟前 (or coloured for failed)
 *
 *  All timestamps come from the aggregated NodeRuntime, which merges
 *  the newest generation's parent + shards (see canvas/nodeRuntime.ts).
 *  Rendered as a single span so overflow ellipsis works cleanly when the
 *  card is narrow. */
function FooterRunSummary({
  runtime,
  runColour,
  statusTitle,
  loading = false,
}: {
  runtime: NodeRuntime | undefined;
  runColour: string;
  statusTitle: string;
  loading?: boolean;
}) {
  const state = runtime?.state;
  const inFlight = state ? IN_FLIGHT_STATES_FOR_TICK.has(state) : false;
  const now = useLiveNow(inFlight);

  const commonStyle: React.CSSProperties = {
    flex: 1,
    minWidth: 0,
    whiteSpace: "nowrap",
    overflow: "hidden",
    textOverflow: "ellipsis",
    fontVariantNumeric: "tabular-nums",
  };

  if (!runtime) {
    return (
      <span
        data-tooltip={loading ? "正在读取运行记录" : "尚未运行"}
        style={{ ...commonStyle, color: "var(--text-subtle)" }}
      >
        {loading ? "读取中…" : "未运行"}
      </span>
    );
  }

  const startTs = runtime.started_ts ?? null;
  const updatedTs = runtime.updated_ts ?? null;

  if (state === "running") {
    const elapsed = startTs != null ? formatCardDuration(startTs, now) : "…";
    return (
      <span
        data-tooltip={statusTitle}
        style={{
          ...commonStyle,
          color: runColour,
          fontWeight: "var(--fw-semibold)",
        }}
      >
        已跑 {elapsed}
      </span>
    );
  }

  if (state === "pending" || state === "assigned") {
    // The stop control and status dot already communicate an in-flight job.
    // Repeating the scheduler phase here made the footer noisy, especially
    // immediately after a click. Progress takes this slot once execution
    // begins; until then leave the body quiet.
    return null;
  }

  // Terminal states — done / failed / cancelled / orphaned. Render
  // elapsed + relative time, coloured red only for failed so the eye
  // catches attention without turning every completed card into noise.
  const elapsed =
    startTs != null && updatedTs != null
      ? formatCardDuration(startTs, updatedTs)
      : null;
  const relative = updatedTs != null ? formatRelativeTime(updatedTs, now) : null;
  const isFailed = state === "failed";
  const parts: string[] = [];
  if (state === "failed") parts.push("失败");
  else if (state === "cancelled") parts.push("已取消");
  else if (state === "orphaned") parts.push("离线");
  if (elapsed) parts.push(elapsed);
  if (relative) parts.push(relative);
  const label = parts.length > 0 ? parts.join(" · ") : state ?? "—";

  return (
    <span
      data-tooltip={`${label} · ${statusTitle}`}
      tabIndex={0}
      style={{
        ...commonStyle,
        color: isFailed ? "var(--status-failed)" : "var(--text-muted)",
        fontWeight: isFailed ? "var(--fw-semibold)" : "var(--fw-regular)",
      }}
    >
      {label}
    </span>
  );
}
