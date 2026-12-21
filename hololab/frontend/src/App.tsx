import { BottomDock } from "./canvas/BottomDock";
import { useDockPreference } from "./canvas/useDockPreference";
import { PANEL_SCOPE_CHOICES } from "./canvas/ScopeFilter";
import { useScopedJobs } from "./canvas/useScopedJobs";
import { initRunTiming, linkRunJob, reportRunTiming, reportRunningTiming, startRunTiming } from "./runTiming";
import { parseExactJSON } from "./exactIntegers";
import { CasesMatrix, CaseSelector, useCases } from "./canvas/Cases";
import { listWorkflowRuns } from "./api";
import { capturePersistedInterface, readInterface, recoverHistoricalInterface } from "./canvas/interfaceSnapshot";
import { WorkflowDevices, useWorkflowDevices, logicalDevices, deviceRoute } from "./canvas/WorkflowDevices";
import { WorkflowArtifactRoots, useWorkflowArtifactRoots } from "./canvas/WorkflowArtifactRoots";
import { PackManager } from "./packs/PackManager";
import { WorkflowVariables } from "./canvas/WorkflowVariables";
import type { VariableDeclarations } from "./wire";
import { canonicalPackageName, packageCatalogIndex } from "./packageIdentity";
import { AnalysisProfiler } from "./canvas/AnalysisProfiler";
import { analysisMetrics } from "./canvas/analysisMetrics";
import { applyStaleness } from "./canvas/applyStaleness";
import { deriveRoutingFromCache } from "./canvas/ifSelectionCache";
import { useExecutionAnalysis, type CanvasJob } from "./canvas/executionAnalysis";
import { reconcileInlineValues } from './canvas/inlineValues';
import { constantFields, constantPresentation, isConstantName } from "./canvas/constants";
import { ifFields, ifPresentation, isIfGraphNode, isIfName } from "./canvas/conditional";
import {
  PORTAL_ID_PARAM,
  isPortalGraphNode,
  isPortalInGraphNode,
  isPortalInName,
  isPortalInNodeData,
  isPortalName,
  isPortalNodeData,
  isPortalOutGraphNode,
  isPortalOutName,
  isPortalOutNodeData,
  portalFields,
  portalInPresentation,
  portalOutPresentation,
  portalSourceIdFromParams,
  referencingPortalOutputs,
  renamePortalInCanvasState,
  resolveThroughPortals,
  suggestPortalInId,
  suggestPortalOutId,
} from "./canvas/portals";
import { PortalInspector } from "./canvas/PortalInspector";
import { computeUpstreamBlockers, resolveEffectiveEdgeSource } from "./canvas/upstreamBlockers";
import { mergeParameterPatch } from "./canvas/PackParameterField";
import { effectiveParameterPins, parameterPinKey, toggleParameterPins } from "./canvas/parameterPins";
import { ExecutableNode } from "./canvas/AssemblyNode";
import { ASSEMBLE, assemblyPresentation, assemblyFields, newAssembly } from "./canvas/assembly";
import { InspectorPreview } from "./canvas/InspectorPreview";
import { FrameSelectedShortcut } from "./canvas/FrameSelectedShortcut";
import { WorkflowConflictDialog } from "./canvas/WorkflowConflictDialog";
import { CanvasControls } from "./canvas/CanvasControls";
import { shouldPanWheel, keepsExistingWheelBehavior } from "./canvas/trackpadNavigation";
// Blueprint canvas — the top-level shell.
//
// Layout:
//   - top:    WorkflowToolbar (name, save/run, run summary chip)
//   - left:   PackPalette
//   - middle: xyflow canvas (algorithm-node instances)
//   - right:  selection inspector / recent jobs, run history
//   - bottom: compute nodes, pulse and resource lenses

import { CanvasToastAnchor, showToast } from "./ui/Toast";
import { omitEmptyOptionalPaths } from "./canvas/optionalPaths";
import { initialParameters } from "./canvas/initialParameters";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Background,
  MiniMap,
  Panel,
  ReactFlow,
  ReactFlowProvider,
  addEdge,
  useEdgesState,
  useNodesState,
  useReactFlow,
  useUpdateNodeInternals,
  type Connection,
  type Edge,
  type EdgeProps,
  type Node,
  type NodeChange,
  type NodeMouseHandler,
  type OnConnect,
  type ReactFlowInstance,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import type {
  CatalogPack,
  ComputeNode,
  Envelope,
  GraphNode as GraphNodeModel,
  JobSummary,
  JobUpdatePayload,
  NodeMetrics,
  NodeOfflinePayload,
  NodeOnlinePayload,
  PreviewReadyPayload,
  CasePreviewNodes,
  SnapshotDetail,
  SnapshotJob,
  WorkflowGraph,
} from "./wire";
import {
  ApiError,
  dispatchNode,
  getComputeNodes,
  getJob,
  getHandle,
  invalidateTypeMetadata,
  getHandleFacts,
  getMetricsHistory,
  getPackCatalog,
  getRecentJobs,
  getSnapshot,
  getWorkflowDraft,
  getWorkflowViewerView,
  rerunFromNode,
  putWorkflowViewerView,
  invalidateWorkflowPreparations,
  type WorkflowViewerView,
} from "./api";
import { validateConnection } from "./canvas/connectionValidation";
import { useConnectionFeedback } from "./canvas/ConnectionFeedback";
import type { DiffItem } from "./canvas/diffGraphs";
import {
  earliestDirtyId,
  staleCount,
  type NodeStaleness,
} from "./canvas/staleness";
import {
  dispatchRunNode,
  PREVIEW_TOGGLE_EVENT,
  RUN_NODE_EVENT,
  type AlgorithmNodeData,
  type NodeRuntime,
  type PreviewShard,
  type PreviewTarget,
  type PreviewToggleDetail,
  type RunNodeDetail,
} from "./canvas/AlgorithmNode";
import type { LiveViewerFrame } from "./canvas/NodeViewerFrame";
import { CommentNode, type CommentNodeData } from "./canvas/CommentNode";
import { ViewNode, type ViewNodeData } from "./canvas/ViewNode";
import { NodeCommentField, normalizeNodeComment } from "./canvas/NodeCommentBanner";
import { canvasDocumentTitle, DEFAULT_DOCUMENT_TITLE } from "./documentTitle";
import {
  algorithmDataForNode,
  algorithmNodeData,
  commentNodeData,
  isCommentGraphNode,
  isNonExecutingGraphNode,
  isViewGraphNode,
} from "./canvas/nodeMeta";
import { Artifacts } from "./Artifacts";
import Library from "./library/Library";
import { Gallery } from "./Gallery";
import { netBus, useReconnectTick } from "./net";
import { ViewerBusScope } from "./canvas/ViewerBus";
import { CanvasContext } from "./canvas/CanvasContext";
import {
  computePreviewNodeOrder,
  previewWorkPriority,
  setActiveHandlePriorities,
  sortPreviewWork,
} from "./canvas/previewLoadOrder";
import { packDisplayNames } from "./packs/packDisplayName";
import { aggregateJobsToRuntime } from "./canvas/nodeRuntime";
import { MobileShell, useIsMobilePortrait } from "./canvas/MobileShell";
import { NodeCreationMenu } from "./canvas/NodeCreationMenu";
import { NodeContextMenu, type NodeMenuPosition } from "./canvas/NodeContextMenu";
import { requestStopNode } from "./canvas/NodeRunControl";
import { AlgorithmReplacementDialog } from "./canvas/AlgorithmReplacementDialog";
import { samePorts, replacementBaselineFromGraph, replacementCandidates, replacementCandidatesFromConnections, replacementDisconnects, reconcileReplacementInputs, replaceAlgorithm } from "./canvas/algorithmReplacement";
import { duplicateInputs, duplicateNode, hydrateDraftEdge, serializeDraftEdge } from "./canvas/nodeDuplicate";
import { newId } from "./newId";
import "./canvas/nodeContextMenu.css";
import { PackPalette } from "./canvas/PackPalette";
import { ComputeNodesPanel } from "./canvas/ComputeNodesPanel";
import { MinimapToggleButton } from "./canvas/MinimapToggleButton";
import "./canvas/inspector.css";
import { NodeInspector } from "./canvas/NodeInspector";
import { METRICS_HISTORY_LIMIT } from "./canvas/NodeMetricsPanel";
import { EdgeInspector } from "./canvas/EdgeInspector";
import { TypedEdge, type TypedEdgeData } from "./canvas/TypedEdge";
import {
  effectiveOutputType,
  formatTypeLabel,
  formatTypeLabelLong,
} from "./canvas/edgeLabels";
import { seedEdgeFacts, seedEdgeSummaryFacts, _resetEdgeSummaryCache } from "./canvas/edgeSummaryCache";
import { RunsPanel } from "./canvas/RunsPanel";
import { useWorkflowFile } from "./canvas/useWorkflowFile";
import { WorkflowFileRecovery } from "./canvas/WorkflowFiles";
import { CapabilityContext, EnvironmentChecks, useCapabilityChecks } from "./canvas/EnvironmentChecks";
import { SnapshotBanner } from "./canvas/SnapshotBanner";
import { SnapshotCanvas } from "./canvas/SnapshotCanvas";
import { SnapshotNodeInspector } from "./canvas/SnapshotNodeInspector";
import { Splitter } from "./canvas/Splitter";
import { useResizableSlot } from "./canvas/useResizableLayout";
import { WorkflowToolbar } from "./canvas/WorkflowToolbar";
import {
  RecentJobsPanel,
  summarise,
  type RecentJobRow,
} from "./canvas/RecentJobsPanel";

const NODE_TYPES = { algorithm: ExecutableNode, view: ViewNode, comment: CommentNode };

// Cheap value-level equality for the aggregated NodeRuntime so the
// setNodes runtime-sync effect can keep node identity stable across
// WS updates that don't actually move a node's state — reference
// equality alone would fail because runtimeByGraphNode is a fresh
// useMemo output on every job_update tick (see canvas/nodeRuntime.ts
// for the aggregation).
function runtimeEqual(a: NodeRuntime | undefined, b: NodeRuntime | undefined): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  if (a.state !== b.state) return false;
  if (a.job_id !== b.job_id) return false;
  if ((a.snapshot_id ?? null) !== (b.snapshot_id ?? null)) return false;
  if ((a.fail_reason ?? null) !== (b.fail_reason ?? null)) return false;
  if ((a.started_ts ?? null) !== (b.started_ts ?? null)) return false;
  if ((a.updated_ts ?? null) !== (b.updated_ts ?? null)) return false;
  const ap = a.progress ?? null;
  const bp = b.progress ?? null;
  if (ap === bp) return true;
  if (!ap || !bp) return false;
  return ap.current === bp.current && ap.total === bp.total;
}

// Merge a compact WS job update into the snapshot-shaped collection that
// drives the canvas.  The update is deliberately sufficient on its own: a
// dispatch can broadcast before its HTTP response tells this tab which new
// (forked) snapshot to display.
const SNAPSHOT_JOB_STATE_RANK: Record<string, number> = {
  pending: 1,
  queued: 1,
  assigned: 2,
  running: 3,
  done: 4,
  failed: 4,
  cancelled: 4,
  interrupted: 4,
};

function mergeSnapshotJobUpdate(
  prev: readonly SnapshotJob[],
  p: JobUpdatePayload,
): SnapshotJob[] {
  const idx = prev.findIndex((j) => j.job_id === p.job_id);
  const now = Date.now() / 1000;
  if (idx >= 0) {
    const existing = prev[idx];
    const existingRank = SNAPSHOT_JOB_STATE_RANK[existing.state] ?? 0;
    const incomingRank = SNAPSHOT_JOB_STATE_RANK[p.state] ?? 0;
    if (incomingRank > 0 && existingRank > incomingRank) {
      return prev as SnapshotJob[];
    }
    const next = prev.slice();
    next[idx] = {
      ...existing,
      state: p.state,
      progress: p.progress ?? existing.progress ?? null,
      fail_reason: p.fail?.reason ?? existing.fail_reason ?? null,
      output_handles: p.output_handles ?? existing.output_handles ?? null,
      expected_shards: existing.expected_shards ?? p.expected_shards ?? null,
      started_ts: existing.started_ts ?? p.started_ts ?? null,
      updated_ts: now,
    };
    return next;
  }
  return prev.concat({
    job_id: p.job_id,
    workflow_id: p.workflow_id,
    node_id: null,
    graph_node_id: p.graph_node_id,
    algorithm_name: p.algorithm_name,
    algorithm_version: p.algorithm_version,
    state: p.state,
    progress: p.progress ?? null,
    fail_reason: p.fail?.reason ?? null,
    fail_exit_code: p.fail?.exit_code ?? null,
    fail_message: p.fail?.message ?? null,
    params: {},
    analysis_params_pending: true,
    input_handles: {},
    output_handles: p.output_handles ?? null,
    parent_job_id: p.parent_job_id ?? null,
    shard_element_id: p.shard_element_id ?? null,
    expected_shards: p.expected_shards ?? null,
    shard_element_ids: p.shard_element_ids ?? null,
    created_ts: now,
    updated_ts: now,
  });
}

/**
 * Keep a real, live job accepted by dispatch while an older analysis response
 * is still in flight. Analysis is eventually-consistent and can describe the
 * previous snapshot; replacing the canvas collection with it used to erase
 * the REST-confirmed job until the next poll.
 */
function retainLiveCanvasJobs(
  analysed: CanvasJob[],
  current: CanvasJob[],
  latestSnapshotId: string | null,
): CanvasJob[] {
  if (!latestSnapshotId) return analysed;
  const seen = new Set(analysed.map((job) => job.job_id));
  const live = current.filter((job) =>
    job.snapshot_id === latestSnapshotId &&
    !seen.has(job.job_id) &&
    ["pending", "assigned", "running"].includes(job.state),
  );
  return live.length ? analysed.concat(live) : analysed;
}

// A workflow-scoped id counter, distinct from xyflow's internal instance ids.
let ID_COUNTER = 1;
function mintId(prefix: string): string {
  return `${prefix}${Date.now().toString(36)}${(ID_COUNTER++).toString(36)}`;
}

// Tiny path-router: four top-level screens.
//   ``/``               — landing page (Gallery)
//   ``/library``        — cross-workflow input assets
//   ``/artifacts``      — cleanup / inventory page
//   ``/w/<id>``         — canvas view for one workflow
//
// Path routing (not hash) because:
//   * ``#w=<id>`` is a URL *fragment*, which the server never sees.
//     Users pasting a workflow URL into a doc or bookmark had a
//     50/50 chance of losing the fragment depending on how the paste
//     tool sanitises it.
//   * Fragments also confused users into thinking the workflow id
//     was cross-tab state — every tab shares localStorage but the
//     hash is per-tab; the misperception was that opening a second
//     tab would move the first one. It doesn't (fragments are
//     per-tab), but path URLs eliminate the ambiguity by looking
//     like real, independent pages.
//
// The server-side SPA fallback (see ``spa_staticfiles.py`` on the
// gateway) hands any non-asset, non-API path back to ``index.html`` so
// a page refresh or a fresh tab on ``/w/<id>`` boots straight into the
// canvas.
//
// No router library — a popstate listener + a switch is ~40 lines and
// makes the SPA fallback contract explicit. react-router would double
// the bundle size for three routes.
type Route =
  | { kind: "gallery" }
  | { kind: "artifacts" }
  | { kind: "library" }
  | { kind: "packs" }
  | { kind: "canvas"; workflowId: string };

function parseRoute(): Route {
  const path = window.location.pathname;
  if (path === "/packs" || path === "/packs/") return { kind: "packs" };
  if (path === "/library" || path === "/library/") return { kind: "library" };
  if (path === "/artifacts" || path.startsWith("/artifacts/")) {
    return { kind: "artifacts" };
  }
  // ``/w/<id>`` — id is anything up to the next ``/`` or the end.
  const m = /^\/w\/([^/]+)/.exec(path);
  if (m) return { kind: "canvas", workflowId: decodeURIComponent(m[1]) };
  return { kind: "gallery" };
}

/** One-shot migration of legacy hash URLs to their path equivalents.
 *
 *  Old bookmarks and copy-paste artefacts still carry ``/#w=<id>`` or
 *  ``/#artifacts``. Rewrite them via ``history.replaceState`` (no
 *  extra history entry) so refresh / share still lands on the canvas.
 *  Run once at module load, before the first ``parseRoute`` call.
 */
function migrateLegacyHash(): void {
  const hash = window.location.hash;
  if (!hash) return;
  const target = (() => {
    if (hash.startsWith("#artifacts")) return "/artifacts";
    const m = /^#w=([^&]+)/.exec(hash);
    if (m) return `/w/${encodeURIComponent(decodeURIComponent(m[1]))}`;
    return null;
  })();
  if (target) {
    window.history.replaceState(null, "", target);
  }
}
migrateLegacyHash();

/** ``pushState`` doesn't fire ``popstate`` — the browser only does
 *  that for back/forward. Callers do it explicitly so the App-level
 *  router refetches ``parseRoute()`` and re-renders.
 */
function pushPath(path: string): void {
  window.history.pushState(null, "", path);
  window.dispatchEvent(new PopStateEvent("popstate"));
}

function navigateToGallery(): void {
  pushPath("/");
}

function navigateToCanvas(workflowId: string): void {
  pushPath(`/w/${encodeURIComponent(workflowId)}`);
}

function navigateToArtifacts(): void {
  pushPath("/artifacts");
}

export default function App() {
  const [route, setRoute] = useState<Route>(() => parseRoute());
  useEffect(() => {
    const onNav = () => setRoute(parseRoute());
    window.addEventListener("popstate", onNav);
    return () => {
      window.removeEventListener("popstate", onNav);
    };
  }, []);

  useEffect(() => {
    if (route.kind !== "canvas") {
      document.title = DEFAULT_DOCUMENT_TITLE;
    }
  }, [route.kind]);

  if (route.kind === "gallery") {
    return (
      <Gallery onOpen={navigateToCanvas} onOpenArtifacts={navigateToArtifacts} onOpenLibrary={() => pushPath("/library")} onOpenPacks={() => pushPath("/packs")} />
    );
  }
  if (route.kind === "packs") return <PackManager onNavigate={pushPath} onBack={navigateToGallery} onOpenWorkflow={navigateToCanvas} />;
  if (route.kind === "library") return <Library onBack={navigateToGallery} />;
  if (route.kind === "artifacts") {
    return <Artifacts onBackToGallery={navigateToGallery} />;
  }
  return (
    <ReactFlowProvider>
      <AppInner
        initialWorkflowId={route.workflowId}
        onExitToGallery={navigateToGallery}
      />
    </ReactFlowProvider>
  );
}

interface AppInnerProps {
  // The workflow the router asked us to open. On mount we fetch it and
  // populate the canvas; if the id is unknown we surface an inline
  // error and fall through to a blank canvas rather than white-screen.
  initialWorkflowId: string;
  // Router-level navigate to the gallery. Called from the top-left
  // "← workflows" link and after `New` clears state.
  onExitToGallery: () => void;
}

const EMPTY_STALENESS: Record<string, NodeStaleness | null> = {};

function AppInner({ initialWorkflowId, onExitToGallery }: AppInnerProps) {
  // Independent sidebar widths and a resizable compute dock.
  const leftDock = useResizableSlot("hl-layout-left", 300, 180, 420);
  const rightDock = useResizableSlot("hl-layout-inspector-right", 380, 320, 400);
  const bottomDock = useResizableSlot("hl-layout-bottom", 400, 160, Number.POSITIVE_INFINITY);
  const [rightTab, setRightTab] = useState<"inspector" | "runs">("runs");
  const [leftTab, setLeftTab] = useDockPreference("hl-layout-left-tab", ["workflow", "packs"] as const, "workflow");
  const [jobsScope, setJobsScope] = useDockPreference("hl-jobs-scope", PANEL_SCOPE_CHOICES, "case");
  const [minimapOpen, setMinimapOpen] = useState(false);

  // Bumped by the WS lifecycle on true reconnects (previously connected →
  // dropped → back). Included in every mount-hydration effect's deps below
  // so a brief gateway restart no longer leaves cards latched in an error
  // state whose ``[handleId]`` / ``[latestSnapshotId]`` deps never change.
  // See ``net.ts`` for the emit semantics; the WS onopen wiring is below.
  const reconnectTick = useReconnectTick();

  // --- catalog + compute nodes -------------------------------------------
  const [catalog, setCatalog] = useState<CatalogPack[]>([]);
  const [computeNodes, setComputeNodes] = useState<ComputeNode[]>([]);
  const [connected, setConnected] = useState(false);
  const [running, setRunning] = useState(false);

  // Per-node rolling metric history for the "server pulse" panel that
  // fills the unified compute sidebar. Seeded from the gateway's
  // in-memory buffer on mount and topped up in real time from WS
  // ``node_metrics`` frames. Bounded per node so a long session doesn't
  // grow this map unboundedly — cap matches the gateway ring.
  const [metricsByNode, setMetricsByNode] = useState<Record<string, NodeMetrics[]>>(
    {},
  );

  // Run membership stays snapshot-scoped. Draft evidence is selected by the
  // gateway across history after configuration and upstream provenance checks.
  // jobsById is the independent recent activity feed.
  const caseJobUpdate = useRef<(update: JobUpdatePayload) => void>(() => {});
  const scopedJobsUpdate = useRef<(update: JobUpdatePayload) => void>(() => {});
  const [latestSnapshotJobs, setLatestSnapshotJobs] = useState<SnapshotJob[]>([]);
  const [ordinaryCanvasJobs, setCanvasJobs] = useState<CanvasJob[]>([]);
  const [previewLoadingByGraphNode, setPreviewLoadingByGraphNode] = useState<Record<string, Record<string, boolean>>>({});
  const [previewFactsPendingByGraphNode, setPreviewFactsPendingByGraphNode] = useState<Record<string, Record<string, boolean>>>({});
  const [previewFactsFailedByGraphNode, setPreviewFactsFailedByGraphNode] = useState<Record<string, Record<string, string>>>({});
  const [previewFactsByGraphNode, setPreviewFactsByGraphNode] = useState<Record<string, Record<string, Record<string, unknown>>>>({});
  const [previewLoadErrorsByGraphNode, setPreviewLoadErrorsByGraphNode] = useState<Record<string, Record<string, string>>>({});
  const [jobsById, setJobsById] = useState<Record<string, RecentJobRow>>({});
  const currentJobsRef = useRef(jobsById);
  currentJobsRef.current = jobsById;

  // Preview state, keyed by graph node id:
  //   * previewsByGraphNode: resolved proxy URLs for each output port that
  //     produced a handle AND has a preview declaration.
  //   * previewShardsByGraphNode: partial-preview data for arrayed nodes
  //     while fanout is in progress. Each entry = one done shard's output
  //     handle for a port; the aggregate parent handle lands in
  //     previewsByGraphNode above only after every shard finishes, so
  //     without this map arrayed drawers show nothing (or, worse, the
  //     last-shard's element dir mistaken for the aggregate — subdirs
  //     ``images``/``sparse`` treated as elements). The drawer picks
  //     partial mode when previewsByGraphNode has no target yet but a
  //     shard array is non-empty.
  //   * previewOpenByGraphNode: which drawer is currently expanded per node
  //     (null / missing = collapsed).
  const [storedPreviewsByGraphNode, setPreviewsByGraphNode] = useState<
    Record<string, Record<string, PreviewTarget>>
  >({});
  const [previewShardsByGraphNode, setPreviewShardsByGraphNode] = useState<
    Record<string, Record<string, PreviewShard[]>>
  >({});
  // Tracks the currently selected execution generation and output handles.
  // A fan-out adds one shard at a time; preserving unrelated preview maps is
  // essential so that one completion cannot blank/re-adopt the whole canvas.
  const previewGenerationByNodeRef = useRef<Record<string, string>>({});
  const previewWorkByKeyRef = useRef<Record<string, string>>({});
  const previewSettledByKeyRef = useRef<Record<string, string>>({});
  // Incrementing one entry remounts only that node's output preview(s).
  const previewRefreshSequence = useRef(0);
  const [previewRefreshByGraphNode, setPreviewRefreshByGraphNode] = useState<Record<string, number>>({});
  const [nodeViewerFramesByGraphNode, setNodeViewerFramesByGraphNode] = useState<
    Record<string, Record<string, LiveViewerFrame[]>>
  >({});
  // Live images may arrive immediately after job_ack, before React commits
  // the matching job row. Keep this wire identity outside render state.
  const graphNodeByJobIdRef = useRef<Record<string, string>>({});
  // One optimistic Recent-jobs row per node. A WS frame can beat the REST
  // response, so both paths consume this mapping before inserting the real row.
  const optimisticJobByGraphNodeRef = useRef<Record<string, string>>({});
  // The node card's lock prevents pointer double-clicks, while this lock
  // protects every event source (context menu and preview controls included)
  // before React has committed the optimistic state.
  const dispatchInFlightByGraphNodeRef = useRef(new Set<string>());
  // A node viewer describes one execution, rather than an ever-growing
  // scrapbook of every execution of the graph node.  When a new run starts,
  // discard the previous run's restored output history before its first live
  // frame arrives; otherwise a completed run at a higher iteration hides a
  // freshly-started run at iteration 0/100.
  const viewerRunByGraphNodeRef = useRef<Record<string, string>>({});
  // Dispatch is the only client-side event guaranteed when a user starts a
  // run.  Websocket updates remain a useful fallback, but cannot be the
  // sole trigger for dropping prior-run viewer history.
  const resetNodeViewerForRun = useCallback((graphNodeId: string, jobId?: string) => {
    if (jobId) viewerRunByGraphNodeRef.current[graphNodeId] = jobId;
    setNodeViewerFramesByGraphNode((prev) => {
      if (!(graphNodeId in prev)) return prev;
      const next = { ...prev };
      delete next[graphNodeId];
      return next;
    });
    // ``history_output`` resolves from this map, so this also prevents a
    // completed predecessor's output handle being rehydrated in the iframe.
    setPreviewsByGraphNode((prev) => {
      if (!(graphNodeId in prev)) return prev;
      const next = { ...prev };
      delete next[graphNodeId];
      return next;
    });
  }, []);

  const resetAllNodeViewersForWorkflowRun = useCallback(() => {
    viewerRunByGraphNodeRef.current = {};
    setNodeViewerFramesByGraphNode({});
    setPreviewsByGraphNode({});
  }, []);
  // Held on a ref so the PREVIEW_TOGGLE_EVENT listener can read the
  // *current* workflow id when persisting a user toggle, without
  // having to re-register the listener each time workflowId changes.
  // Set below in the workflowId useEffect.
  const workflowIdRef = useRef<string | null>(null);
  const saveRecipeRef = useRef<() => Promise<void>>(async () => {});
  // Mirrors ``latestSnapshotId`` so the WS ``job_update`` handler —
  // registered once at mount — can gate upserts into
  // ``latestSnapshotJobs`` by snapshot without re-subscribing on every
  // dispatch. See the handler in the WS effect below for the fan-out
  // shard timing this closes off.
  const latestSnapshotIdRef = useRef<string | null>(null);
  // WS frames can legitimately precede the dispatch HTTP response. Keep the
  // newest frame for each yet-to-be-selected snapshot so a Fork does not lose
  // its real PENDING/ASSIGNED/RUNNING state during that hand-off.
  const stagedJobUpdatesBySnapshotRef = useRef<
    Map<string, Map<string, JobUpdatePayload>>
  >(new Map());
  // Set by ``onLoad`` right before it seeds jobs directly from its own
  // ``getSnapshot`` result. Read by the ``latestSnapshotId`` sync
  // effect so it can skip re-fetching the same snapshot on cold-start.
  // Cleared after one use. Any subsequent latestSnapshotId change (a
  // run-then-dispatch, a WS-triggered snapshot bump) falls through to
  // the effect's normal fetch.
  const seededSnapshotIdRef = useRef<string | null>(null);
  const [variables, setVariables] = useState<VariableDeclarations>({});
  const [casePreviewNodes, setCasePreviewNodes] = useState<CasePreviewNodes>({});
  const [pinnedParams, setPinnedParams] = useState<Record<string, string[]>>({});
  const [previewOpenByGraphNode, setPreviewOpenByGraphNode] = useState<
    Record<string, string | null>
  >({});
  // True from the moment ``onLoad`` starts the runs → snapshot → handle
  // fan-out until the full batch commits. Fed to AlgorithmNode via
  // CanvasContext so open-drawer nodes render a neutral "loading"
  // placeholder during that window instead of the flicker sequence
  // "尚未运行 → 产物已被清理 → 蓝色 loading" the persisted
  // ``preview_open`` slot produced on every cold load.
  const [hydratingPreviews, setHydrating] = useState(false);
  const [awaitingInitialEvidence, setAwaitingInitialEvidence] = useState(false);
  const hydrating = awaitingInitialEvidence || hydratingPreviews;
  // Initial REST and the first WS ``node_online`` often arrive together.
  // Coalesce their catalog refreshes so the second result cannot restart the
  // workflow hydrator while its first request is still in flight.
  const typeGenerationRef = useRef<string | undefined>(undefined);
  const typeGeneration = catalog.find(pack => pack.type_generation)?.type_generation ?? "";
  const catalogRefreshRef = useRef<Promise<void> | null>(null);
  const catalogRefreshedAtRef = useRef<number | null>(null);
  const catalogRefreshQueuedRef = useRef(false);

  const refreshCatalog = useCallback(async function refresh(force = false): Promise<void> {
    if (catalogRefreshRef.current) {
      catalogRefreshQueuedRef.current ||= force;
      return catalogRefreshRef.current;
    }
    // Initial WS inventory announcements are informational duplicates of the
    // startup REST fetch. Keep genuine later online/offline refreshes intact.
    if (!force && catalogRefreshedAtRef.current !== null && performance.now() - catalogRefreshedAtRef.current < 1_000) return;
    const request = (async () => {
      try {
        const [cat, nodes] = await Promise.all([getPackCatalog(), getComputeNodes()]);
        const generation = cat.find(pack => pack.type_generation)?.type_generation;
        if (typeGenerationRef.current !== generation) {
          invalidateTypeMetadata();
          _resetEdgeSummaryCache();
          typeGenerationRef.current = generation;
        }
        setCatalog([
          ...cat,
          constantPresentation(false),
          constantPresentation(true),
          ifPresentation(),
          portalInPresentation(),
          portalOutPresentation(),
          assemblyPresentation(nodes.filter(n => n.intrinsics?.includes("array-assemble")).map(n => n.node_id)),
        ]);
        setComputeNodes(nodes);
        catalogRefreshedAtRef.current = performance.now();
      } catch (e) {
        console.warn("catalog refresh failed", e);
      } finally {
        catalogRefreshRef.current = null;
        if (catalogRefreshQueuedRef.current) {
          catalogRefreshQueuedRef.current = false;
          void refresh(true);
        }
      }
    })();
    catalogRefreshRef.current = request;
    return request;
  }, []);

  useEffect(() => {
    void refreshCatalog();
    // reconnectTick bump = network came back after a drop; re-hydrate.
  }, [refreshCatalog, reconnectTick]);

  // On first mount, seed the jobs table from REST so a page refresh doesn't
  // clear the recent-runs view.
  useEffect(() => {
    void getRecentJobs()
      .then((rows) => {
        const summaries = rows as unknown as JobSummary[];
        setJobsById((prev) => {
          const next = { ...prev };
          for (const j of summaries) {
            next[j.job_id] = jobToRow(j);
          }
          return next;
        });
        // Deliberately does NOT seed per-graph-node runtime here. The
        // /api/jobs feed spans every snapshot for the workflow, and
        // last-write-wins on graph_node_id lets an older failed job
        // overwrite the current snapshot's done attribution — that was
        // the "canvas red but Run History current is green" bug.
        // Node runtime is derived elsewhere from the visible snapshot's
        // jobs only; the RecentJobsPanel is what wants the flat feed.
      })
      .catch(() => {
        /* ignore — first paint keeps working with empty state */
      });
  }, [reconnectTick]);

  // Seed the pulse panel with whatever history the gateway already
  // buffered so the sparklines aren't empty on first paint. The WS
  // subscription below tops this up in real time.
  useEffect(() => {
    void getMetricsHistory()
      .then((resp) => {
        setMetricsByNode(resp.nodes ?? {});
      })
      .catch(() => {
        /* ignore — WS will populate on the next sample */
      });
  }, [reconnectTick]);

  // --- WS subscription ---------------------------------------------------
  useEffect(() => {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const url = `${proto}://${location.host}/ws/frontend`;

    let closed = false;
    let backoff = 1000;

    const connect = () => {
      const ws = new WebSocket(url);
      ws.onopen = () => {
        setConnected(true);
        backoff = 1000;
        // netBus.markConnected only emits ``reconnect`` on a true
        // reconnect (previously connected → dropped → back), so first
        // page-load doesn't cause a redundant re-hydration burst.
        netBus.markConnected();
      };
      ws.onclose = () => {
        setConnected(false);
        netBus.markDisconnected();
        if (!closed) window.setTimeout(connect, backoff);
        backoff = Math.min(backoff * 2, 30000);
      };
      ws.onerror = () => ws.close();
      ws.onmessage = (evt) => {
        try {
          const env = parseExactJSON(evt.data) as Envelope;
          handle(env);
        } catch (e) {
          console.warn("bad wire frame", e);
        }
      };
    };

    const handle = (env: Envelope) => {
      if (env.kind === "node_online" || env.kind === "node_offline") {
        void refreshCatalog(true);
        if (env.kind === "node_online") {
          const _p = env.payload as NodeOnlinePayload;
          void _p;
        }
        if (env.kind === "node_offline") {
          const _p = env.payload as NodeOfflinePayload;
          void _p;
        }
      } else if (env.kind === "node_metrics") {
        // Live per-node CPU / mem / GPU sample. Append into the bounded
        // ring for this node; the pulse panel derives sparklines
        // straight off this state. Skip frames without a node_id (the
        // gateway always stamps one on rebroadcast, but be defensive).
        const p = env.payload as NodeMetrics;
        if (!p.node_id) return;
        const nid = p.node_id;
        setMetricsByNode((prev) => {
          const cur = prev[nid] ?? [];
          const next = cur.concat(p);
          const trimmed =
            next.length > METRICS_HISTORY_LIMIT
              ? next.slice(next.length - METRICS_HISTORY_LIMIT)
              : next;
          return { ...prev, [nid]: trimmed };
        });
      } else if (env.kind === "run_timing_link") {
        const link = env.payload as { timing_id: string; job_id: string };
        linkRunJob(link.timing_id, link.job_id);
      } else if (env.kind === "job_update") {
        analysisMetrics.ws++;
        const p = env.payload as JobUpdatePayload;
        scopedJobsUpdate.current(p);
        if (
          p.workflow_id === workflowIdRef.current &&
          !p.parent_job_id &&
          (p.state === "done" || p.state === "failed" || p.state === "cancelled" || p.state === "interrupted")
        ) {
          setRunsPanelRefreshToken((t) => t + 1);
        }
        if (p.workflow_id === workflowIdRef.current && p.state === "running" && p.graph_node_id && p.snapshot_id) {
          reportRunningTiming({
            workflowId: p.workflow_id, nodeId: p.graph_node_id, snapshotId: p.snapshot_id, jobId: p.job_id,
          });
        }
        if (p.case_id) {
          caseJobUpdate.current(p);
          setViewingSnapshot(previous => previous && previous.snapshot_id === p.snapshot_id
            ? { ...previous, jobs: mergeSnapshotJobUpdate(previous.jobs, p) }
            : previous);
          return;
        }
        if (p.workflow_id !== workflowIdRef.current) return;
        if (p.graph_node_id) graphNodeByJobIdRef.current[p.job_id] = p.graph_node_id;
        if (
          !caseScopeRef.current &&
          p.graph_node_id &&
          (p.state === "queued" || p.state === "running") &&
          viewerRunByGraphNodeRef.current[p.graph_node_id] !== p.job_id
        ) {
          resetNodeViewerForRun(p.graph_node_id, p.job_id);
        }

        // Update the jobs table (drives the panel + summary). The wire
        // payload wins for the fields it names; anything else is preserved
        // from the previous snapshot so we don't lose eg the initial
        // created_ts once REST updates roll in.
        // A fan-out broadcasts one update for its parent and many more for
        // its shards. Only the parent is the run the click created; letting a
        // first shard consume the optimistic row causes a visible flicker.
        const isParentJob = !p.parent_job_id;
        const optimisticId = p.graph_node_id && isParentJob
          ? optimisticJobByGraphNodeRef.current[p.graph_node_id]
          : undefined;
        if (p.graph_node_id && isParentJob) delete optimisticJobByGraphNodeRef.current[p.graph_node_id];
        setJobsById((prev) => {
          const withoutOptimistic = optimisticId
            ? Object.fromEntries(Object.entries(prev).filter(([id]) => id !== optimisticId))
            : prev;
          const existing = withoutOptimistic[p.job_id];
          const now = Date.now() / 1000;
          const next: RecentJobRow = {
            ...(existing ?? {
              job_id: p.job_id,
              algorithm_name: p.algorithm_name,
              algorithm_version: p.algorithm_version,
              graph_node_id: p.graph_node_id,
              created_ts: now,
              state: p.state,
              progress: null,
              updated_ts: now,
              fail_reason: null,
            }),
            state: p.state,
            progress: p.progress ?? existing?.progress ?? null,
            fail_reason: p.fail?.reason ?? existing?.fail_reason ?? null,
            updated_ts: now,
            // Preserve started_ts once set; WS payload carries it only on
            // the RUNNING transition frame (null/absent on later frames).
            started_ts: existing?.started_ts ?? p.started_ts ?? null,
            // Fan-out linkage — sticky like started_ts; only shards ever
            // carry these and they don't change over the job's lifetime.
            parent_job_id: existing?.parent_job_id ?? p.parent_job_id ?? null,
            shard_element_id:
              existing?.shard_element_id ?? p.shard_element_id ?? null,
            // Planned shard count — sticky, set once on the parent at
            // fan-out start. Preserve across frames so a later WS update
            // (which omits it on shards) doesn't null it out.
            expected_shards:
              existing?.expected_shards ?? p.expected_shards ?? null,
            // Batched-shard element list — sticky like ``shard_element_id``.
            // Set on the shard at creation and never changes; batch=1
            // shards leave this null.
            shard_element_ids:
              existing?.shard_element_ids ?? p.shard_element_ids ?? null,
          };
          // Preserve workflow_id (carried on the wire but not on the panel row shape).
          (next as unknown as { workflow_id?: string }).workflow_id =
            (existing as unknown as { workflow_id?: string })?.workflow_id ??
            p.workflow_id;
          return { ...withoutOptimistic, [p.job_id]: next };
        });

        // The Jobs panel is a workflow-wide activity feed, whereas the
        // canvas is snapshot-scoped. A Fork's first WS frame is emitted
        // before the dispatch response carries its new snapshot id, so stage
        // it first; the response handler installs it into the canvas below.
        if (p.workflow_id === workflowIdRef.current && p.snapshot_id) {
          let staged = stagedJobUpdatesBySnapshotRef.current.get(p.snapshot_id);
          if (!staged) {
            staged = new Map();
            stagedJobUpdatesBySnapshotRef.current.set(p.snapshot_id, staged);
          }
          staged.set(p.job_id, p);
          if (p.snapshot_id === latestSnapshotIdRef.current) {
            setLatestSnapshotJobs((prev) => mergeSnapshotJobUpdate(prev, p));
          }
        }

        // The Jobs panel is able to upsert a new job directly from WS, but
        // canvasJobs used to only ``map`` existing identities. A RUNNING frame
        // that won the race against the initiating tab's dispatch response was
        // therefore visible in Recent jobs yet silently lost by the node dot.
        //
        // Snapshot identity, not graph_node_id, authorises this insertion.
        // A graph node can have older attempts and fan-out shards; replacing
        // by graph node would let an unrelated generation steal the card.
        const currentSnapshotId = p.snapshot_id;
        if (p.workflow_id === workflowIdRef.current && currentSnapshotId) {
          if (currentSnapshotId === latestSnapshotIdRef.current) {
            setCanvasJobs((prev) => {
              const index = prev.findIndex((job) => job.job_id === p.job_id);
              if (index >= 0) {
                const merged = mergeSnapshotJobUpdate([prev[index]], p)[0];
                const next = prev.slice();
                next[index] = { ...merged, snapshot_id: prev[index].snapshot_id };
                return next;
              }
              return prev.concat({
                ...mergeSnapshotJobUpdate([], p)[0],
                snapshot_id: currentSnapshotId,
              });
            });
          } else if (
            p.graph_node_id &&
            (dispatchInFlightByGraphNodeRef.current.has(p.graph_node_id) ||
              p.state === "running" ||
              p.state === "done")
          ) {
            // A Fork from another tab or from a slow dispatch whose HTTP
            // response hasn't returned yet moved the head snapshot forward.
            // Refresh so canvasJobs / analysis catch up instead of dropping
            // the new snapshot's WS progress frames.
            setSnapshotRefreshTick((tick) => tick + 1);
          }
        }
      } else if (env.kind === "preview_ready") {
        const p = env.payload as PreviewReadyPayload;
        if (caseScopeRef.current) return;
        const graphNodeId = graphNodeByJobIdRef.current[p.job_id];
        if (!graphNodeId) return;
        const frame: LiveViewerFrame = {
          proxy_url: p.proxy_url,
          iteration: p.iteration ?? null,
          node_id: p.node_id ?? null,
        };
        setNodeViewerFramesByGraphNode((prev) => {
          const byViewer = { ...(prev[graphNodeId] ?? {}) };
          const prior = byViewer[p.preview_id] ?? [];
          const index = prior.findIndex((item) =>
            frame.iteration != null
              ? item.iteration === frame.iteration
              : item.proxy_url === frame.proxy_url,
          );
          const next = index >= 0
            ? prior.map((item, i) => (i === index ? frame : item))
            : prior.concat(frame);
          next.sort((a, b) => (a.iteration ?? -1) - (b.iteration ?? -1));
          byViewer[p.preview_id] = next;
          return { ...prev, [graphNodeId]: byViewer };
        });
      }
    };

    connect();
    return () => {
      closed = true;
    };
  }, [refreshCatalog, resetNodeViewerForRun]);

  // --- workflow model ---------------------------------------------------
  const [workflowId, setWorkflowId] = useState<string | null>(null);
  const workflowDevices = useWorkflowDevices(workflowId, reconnectTick);
  const workflowArtifactRoots = useWorkflowArtifactRoots(workflowId, reconnectTick);
  const [addedDevices, setAddedDevices] = useState<string[]>([]);
  useEffect(() => { setAddedDevices([]); }, [workflowId]);
  const workflowLoadRef = useRef<{ id: string; abort: AbortController; promise: Promise<void> } | null>(null);
  const [viewerView, setViewerView] = useState<WorkflowViewerView | null>(null);
  const [viewerViewLoaded, setViewerViewLoaded] = useState(false);
  const [viewerViewManaged, setViewerViewManaged] = useState(false);

  // Default camera state is deliberately outside the graph/autosave
  // transaction. It changes only through the viewer's explicit “set/reset
  // default” commands; normal orbit/zoom remains local to that viewer.
  useEffect(() => {
    if (!workflowId) {
      setViewerView(null);
      setViewerViewLoaded(true);
      setViewerViewManaged(false);
      return;
    }
    setViewerView(null);
    setViewerViewLoaded(false);
    setViewerViewManaged(false);
    let cancelled = false;
    void getWorkflowViewerView(workflowId)
      .then(({ view }) => {
        if (cancelled) return;
        setViewerView(view);
        setViewerViewManaged(true);
        setViewerViewLoaded(true);
      })
      .catch((error) => {
        if (cancelled) return;
        console.warn("workflow viewer-view load failed", error);
        setViewerViewLoaded(true);
      });
    return () => { cancelled = true; };
  }, [workflowId]);

  const setWorkflowViewerDefault = useCallback((view: WorkflowViewerView | null) => {
    const workflow = workflowIdRef.current;
    if (!workflow) return;
    // This function is intentionally called only for an explicit context-menu
    // action. Never turn camera drags into workflow writes.
    void putWorkflowViewerView(workflow, view)
      .then(() => {
        setViewerView(view);
        setViewerViewManaged(true);
        setViewerViewLoaded(true);
      })
      .catch((error) => console.warn("workflow default viewer-view save failed", error));
  }, []);
  const [conflictDialogOpen, setConflictDialogOpen] = useState(false);
  const [conflictSummary, setConflictSummary] = useState<string>();
  const [workflowFileError, setWorkflowFileError] = useState<string>("");
  const [workflowName, setWorkflowName] = useState<string>("untitled");
  useEffect(() => {
    document.title = canvasDocumentTitle(workflowName, workflowId !== null);
  }, [workflowName, workflowId]);
  useEffect(() => () => {
    document.title = DEFAULT_DOCUMENT_TITLE;
  }, []);
  // The past run (if any) the user has opened on the canvas via the
  // Runs panel. When non-null the middle column swaps from the editable
  // draft ReactFlow to a read-only SnapshotCanvas and a "read-only" banner
  // strip sits at the top. Setting this back to null returns to the draft.
  const [viewingSnapshot, setViewingSnapshot] = useState<SnapshotDetail | null>(null);
  const [snapshotError, setSnapshotError] = useState<string | null>(null);
  // Independent selection state for the snapshot canvas so it doesn't
  // collide with the draft's xyflow selection when we toggle in/out.
  const [snapshotSelectedGraphNodeId, setSnapshotSelectedGraphNodeId] = useState<
    string | null
  >(null);
  // Snapshot-view edge selection: lifted to App so the App-owned
  // bottom inspector can switch between NodeInspector and EdgeInspector.
  // (The draft view derives ``selectedEdge`` from xyflow's own
  // ``edge.selected`` flag — same pattern the existing draft node
  // selection uses via ``selectedNode``.)
  const [snapshotPreviewData, setSnapshotPreviewData] = useState<{ snapshotId: string; nodeId: string; data: AlgorithmNodeData } | null>(null);
  const [snapshotSelectedEdgeId, setSnapshotSelectedEdgeId] = useState<
    string | null
  >(null);
  const [nodes, setNodes, onNodesChange] = useNodesState<Node<any>>([]);
  const [edges, setEdges, onEdgesChange] = useEdgesState<Edge<TypedEdgeData>>([]);
  const [edgeIssues, setEdgeIssues] = useState<NonNullable<import("./canvas/executionAnalysis").ExecutionAnalysis["issues"]>>([]);
  const [conditionalRouting, setConditionalRouting] = useState<import("./wire").ConditionalRouting | null>(null);
  useEffect(() => { setConditionalRouting(null); }, [workflowId]);
  // Reconcile every draft edge mutation (connect, keyboard/multi-delete,
  // upstream-node deletion, hydration). Snapshots render through a separate canvas.
  useEffect(() => {
    if (viewingSnapshot) return;
    setNodes(current => {
      let changed = false;
      const next = current.map(n => {
        const d = algorithmDataForNode(n);
        if (!d) return n;
        const values = reconcileInlineValues(d.pack.inputs, d.port_values,
          edges.filter(e => e.target === n.id).map(e => e.targetHandle),
          !!(d.arrayed_toggle && d.pack.arrayable));
        if (values === d.port_values || (!d.port_values && !Object.keys(values).length)) return n;
        changed = true;
        return {...n, data: {...n.data, port_values: values}};
      });
      return changed ? next : current;
    });
  }, [edges, nodes, viewingSnapshot, setNodes]);
  // Stable refs so onSelectEdge doesn't depend on edges/nodes and
  // doesn't need to be recreated (which would remount all TypedEdge
  // instances via edgeTypes useMemo).
  const edgesRef = useRef(edges);
  edgesRef.current = edges;
  const nodesRef = useRef(nodes);
  nodesRef.current = nodes;
  // Controlled-state callback for chip clicks: selects this edge and
  // deselects all others + all nodes, so EdgeInspector reliably reflects
  // the selection (rf.setEdges bypasses the controlled state and gets
  // overwritten on the next render that re-applies the edges prop).
  const onSelectEdge = useCallback(
    (id: string) => {
      onEdgesChange(
        edgesRef.current.map((e) => ({
          id: e.id,
          type: "select" as const,
          selected: e.id === id,
        })),
      );
      onNodesChange(
        nodesRef.current
          .filter((n) => n.selected)
          .map((n) => ({ id: n.id, type: "select" as const, selected: false })),
      );
    },
    [onEdgesChange, onNodesChange],
  );
  const [portalDeleteGuard, setPortalDeleteGuard] = useState<{
    pendingDelete: Node[];
    blockedPortals: Array<{ portalInId: string; outputIds: string[] }>;
  } | null>(null);

  const commitDeleteNodes = useCallback(
    (deleted: Node[]) => {
      const ids = new Set(deleted.map((node) => node.id));
      // Catalog recovery must not resurrect intentionally deleted draft nodes.
      const wire = lastHydratedWireRef.current;
      if (wire) lastHydratedWireRef.current = {
        ...wire,
        nodes: wire.nodes.filter(node => !ids.has(node.id)),
        edges: wire.edges.filter(edge => !ids.has(edge.source) && !ids.has(edge.target)),
      };
      setCasePreviewNodes(current => Object.fromEntries(
        Object.entries(current).filter(([, id]) => !ids.has(id)),
      ));
      setNodes((current) => current.filter((node) => !ids.has(node.id)));
      setEdges((current) => current.filter((edge) => !ids.has(edge.source) && !ids.has(edge.target)));
    },
    [setNodes, setEdges],
  );

  const findBlockedPortalDeletes = useCallback(
    (deleted: readonly Node[]) => {
      const ids = new Set(deleted.map((node) => node.id));
      const blocked: Array<{ portalInId: string; outputIds: string[] }> = [];
      for (const node of deleted) {
        if (isPortalInNodeData(node.data as AlgorithmNodeData | undefined)) {
          const outputs = referencingPortalOutputs(nodesRef.current, node.id, ids);
          if (outputs.length > 0) {
            blocked.push({ portalInId: node.id, outputIds: outputs.map((o) => o.id) });
          }
        }
      }
      return blocked;
    },
    [],
  );

  // React Flow's keyboard deletion is internally optimistic. Keep the
  // controlled arrays authoritative so deleting a selected view sticker (or
  // any connected node) cannot be reverted by the next render.
  // Deleting a portal-in that still has referencing portal-out nodes must NEVER
  // silently cascade-delete those outputs; surface an explicit guard instead.
  const onNodesDelete = useCallback(
    (deleted: Node[]) => {
      const blocked = findBlockedPortalDeletes(deleted);
      if (blocked.length > 0) {
        setPortalDeleteGuard({ pendingDelete: deleted, blockedPortals: blocked });
        return;
      }
      commitDeleteNodes(deleted);
    },
    [commitDeleteNodes, findBlockedPortalDeletes],
  );

  const onBeforeDelete = useCallback(
    async ({ nodes: toDelete }: { nodes: Node[]; edges: Edge[] }) => {
      const blocked = findBlockedPortalDeletes(toDelete);
      if (blocked.length > 0) {
        setPortalDeleteGuard({ pendingDelete: toDelete, blockedPortals: blocked });
        return false;
      }
      return true;
    },
    [findBlockedPortalDeletes],
  );
  // Keep keyboard deletion reliable for controlled nodes. In particular a
  // view's preview DOM can own focus after a drag; handle the canvas-level
  // shortcut from our source-of-truth selection rather than assuming a pack
  // node renderer owns focus.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (viewingSnapshot || (event.key !== "Backspace" && event.key !== "Delete")) return;
      const target = event.target as HTMLElement | null;
      if (target?.closest("dialog[open], input, textarea, [contenteditable='true']")) return;
      const deleted = nodes.filter((node) => node.selected);
      if (deleted.length === 0) return;
      event.preventDefault();
      onNodesDelete(deleted);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [nodes, onNodesDelete, viewingSnapshot]);
  const onNodeClick: NodeMouseHandler = useCallback(
    (event, clicked) => {
      const keepExisting = event.ctrlKey || event.metaKey;
      setNodes((current) =>
        current.map((node) => ({
          ...node,
          selected: node.id === clicked.id ? (keepExisting ? !node.selected : true) : keepExisting ? node.selected : false,
        })),
      );
    },
    [setNodes],
  );
  const edgeTypes = useMemo(
    () => ({
      typed: (props: EdgeProps) => (
        <TypedEdge {...props} onSelect={onSelectEdge} />
      ),
    }),
    [onSelectEdge],
  );
  // Imperative "re-measure this node" — used defensively after graph
  // hydration to nudge xyflow into re-parsing handle positions even
  // when the DOM element's dimensions didn't change (e.g. a fresh
  // page load whose initial adopt-then-adopt sequence races the
  // ResizeObserver's first callback and leaves ``handleBounds``
  // stuck at ``undefined``). Cheap: it just schedules a rAF that
  // measures the still-existing DOM. See canvas/CanvasContext.ts
  // for the full failure-mode notes.
  const updateNodeInternals = useUpdateNodeInternals();
  // Frozen graph from the most-recent snapshot. Null when no snapshot exists
  // yet. Used by draftDiff to populate the "草稿有结构改动" sentinel row.
  const [latestSnapshotGraph, setLatestSnapshotGraph] = useState<WorkflowGraph | null>(
    null,
  );
  // ID of the most-recent snapshot for this workflow. Null until hydration.
  // Used to highlight the "当前" chip in RunsPanel while in draft view.
  const [latestSnapshotId, setLatestSnapshotId] = useState<string | null>(null);
  const [snapshotRefreshTick, setSnapshotRefreshTick] = useState(0);
  // Incremented after every single-node dispatch so RunsPanel re-fetches its
  // list and shows the new snapshot row without requiring a manual Refresh.
  const [runsPanelRefreshToken, setRunsPanelRefreshToken] = useState(0);

  const cases = useCases(workflowId, reconnectTick + runsPanelRefreshToken, connected);
  useEffect(() => {
    caseJobUpdate.current = cases.onJobUpdate;
    return () => { caseJobUpdate.current = () => {}; };
  }, [cases.onJobUpdate]);
  const caseNames = useMemo(
    () => Object.fromEntries(cases.data.cases.map(item => [item.case_id, item.name])),
    [cases.data.cases],
  );
  const selectedCaseName = cases.selected ? (caseNames[cases.selected] ?? cases.selected) : undefined;
  const caseAttemptsFingerprint = useMemo(
    () => JSON.stringify(cases.data.attempts.filter(a => a.snapshot_id).map(a => [a.snapshot_id, a.state])),
    [cases.data.attempts],
  );
  const scopedJobs = useScopedJobs(
    workflowId,
    jobsScope,
    cases.selected,
    `${reconnectTick}:${runsPanelRefreshToken}:${caseAttemptsFingerprint}`,
  );
  useEffect(() => {
    scopedJobsUpdate.current = scopedJobs.onJobUpdate;
    return () => { scopedJobsUpdate.current = () => {}; };
  }, [scopedJobs.onJobUpdate]);
  const canvasJobs = cases.caseScoped ? cases.canvasJobs : ordinaryCanvasJobs;
  const previewsByGraphNodeRef = useRef<Record<string, Record<string, PreviewTarget>>>({});
  const previewsByGraphNode = useMemo(() => {
    if (!cases.caseScoped && cases.data.cases.length <= 1) {
      previewsByGraphNodeRef.current = storedPreviewsByGraphNode;
      return storedPreviewsByGraphNode;
    }
    const visible = new Set(canvasJobs.flatMap(job => Object.values(job.output_handles ?? {})));
    const prev = previewsByGraphNodeRef.current;
    const next: Record<string, Record<string, PreviewTarget>> = {};
    let changed = Object.keys(prev).length !== Object.keys(storedPreviewsByGraphNode).length;
    for (const [node, ports] of Object.entries(storedPreviewsByGraphNode)) {
      const filtered = Object.entries(ports).filter(([, preview]) => visible.has(preview.handle_id));
      const prevPorts = prev[node];
      if (
        prevPorts &&
        Object.keys(prevPorts).length === filtered.length &&
        filtered.every(([port, preview]) => prevPorts[port] === preview)
      ) {
        next[node] = prevPorts;
      } else {
        next[node] = Object.fromEntries(filtered);
        changed = true;
      }
    }
    if (!changed) return prev;
    previewsByGraphNodeRef.current = next;
    return next;
  }, [canvasJobs, cases.caseScoped, cases.data.cases.length, storedPreviewsByGraphNode]);
  const visibleCaseValuesRef = useRef<Record<string, unknown>>({});
  const visibleCaseValues = useMemo(() => {
    const next = Object.fromEntries(
      Object.entries(variables).flatMap(([name, declaration]) => {
        const key = declaration.case_value_key || name;
        return Object.hasOwn(cases.values, key) ? [[name, cases.values[key]]] : [];
      }),
    );
    const prev = visibleCaseValuesRef.current;
    const nextKeys = Object.keys(next);
    if (
      nextKeys.length === Object.keys(prev).length &&
      nextKeys.every((k) => Object.is(prev[k], next[k]))
    ) {
      return prev;
    }
    visibleCaseValuesRef.current = next;
    return next;
  }, [variables, cases.values]);
  const caseNodeRunnerRef = useRef<typeof cases.runNode | null>(null);
  caseNodeRunnerRef.current = cases.caseScoped ? cases.runNode : null;
  const caseScopeRef = useRef(false);
  caseScopeRef.current = cases.caseScoped;

  const cachedConditionalRouting = useMemo(
    () =>
      deriveRoutingFromCache({
        nodes,
        edges,
        variables,
        caseValues: visibleCaseValues,
        caseCache: cases.ifSelections,
      }),
    [nodes, edges, variables, visibleCaseValues, cases.ifSelections],
  );
  const effectiveConditionalRouting = cachedConditionalRouting ?? conditionalRouting;

  const onRefreshIfSelection = useCallback(
    (nodeId: string) => {
      if (viewingSnapshot) return;
      const target = nodes.find((n) => n.id === nodeId);
      const data = target ? algorithmDataForNode(target) : null;
      if (!data) return;
      const rawCond = data.params?.condition;
      const binding = data.param_bindings?.condition ?? "";
      void cases.refreshIfSelection(nodeId, {
        condition: typeof rawCond === "string" ? rawCond : "",
        condition_binding: binding,
        variables,
        variable_values: visibleCaseValues,
      });
    },
    [viewingSnapshot, nodes, cases.refreshIfSelection, variables, visibleCaseValues],
  );

  // Node runtime = aggregate of the visible snapshot's jobs (draft view →
  // validated history; snapshot view → viewingSnapshot). Fan-out aggregation
  // lives in canvas/nodeRuntime.ts. Memoised so the setNodes runtime-sync
  // effect only fires when the underlying jobs actually change.
  const runtimeByGraphNode = useMemo(
    () => aggregateJobsToRuntime(viewingSnapshot?.jobs ?? canvasJobs),
    [viewingSnapshot, canvasJobs],
  );

  // Keep latestSnapshotJobs synced with latestSnapshotId. Covers both
  // page-load hydration and the single-node-dispatch case where the
  // handler bumps latestSnapshotId to a freshly-created snapshot.
  //
  // The ref update below runs first so a WS ``job_update`` arriving
  // between the state commit and the fetch's return knows which
  // snapshot the array now represents — without it, an upsert would
  // either drop (stale ref = prior snapshot) or leak (ref never
  // moved). Clearing the array before the fetch keeps stale rows
  // from a previous snapshot out of the merge window: they'd
  // otherwise be preserved as "not in fetch" entries.
  //
  // Merge on fetch (not overwrite) protects against the narrow race
  // where a background-created shard's WS frame arrives before the
  // fetch's DB read caught the same shard row: without the merge,
  // the fetch would replace the WS-appended row with a shard-less
  // snapshot and, absent another WS frame for that shard, the node
  // would show a stale sub-state (e.g. shard-pending seen via WS,
  // never re-fetched because we already have the id).
  useEffect(() => {
    latestSnapshotIdRef.current = latestSnapshotId;
    if (!latestSnapshotId) {
      setLatestSnapshotJobs([]);
      return;
    }
    // Cold-load skip: onLoad's hydration loop already fetched this
    // snapshot and seeded jobs. Firing another getSnapshot here would
    // (a) clear the seeded jobs, then (b) issue a duplicate network
    // request. Consume the ref and short-circuit. The seeded jobs
    // remain in place; WS ``job_update`` frames still apply via the
    // handler in the ws-effect below.
    if (seededSnapshotIdRef.current === latestSnapshotId) {
      seededSnapshotIdRef.current = null;
      return;
    }
    // A dispatch response may have already seeded this snapshot from a real
    // PENDING/ASSIGNED WS/API record. Keep that immediate in-flight evidence
    // while the authoritative snapshot fetch is in flight.
    if (!stagedJobUpdatesBySnapshotRef.current.get(latestSnapshotId)?.size) {
      setLatestSnapshotJobs([]);
    }
    let cancelled = false;
    void getSnapshot(latestSnapshotId)
      .then((snap) => {
        if (cancelled) return;
        // Update the frozen graph so draftDiff clears immediately after any
        // run (dispatchNode or runWorkflow) without requiring a page refresh.
        setLatestSnapshotGraph(snap.graph);
        setLatestSnapshotJobs((prev) => {
          const byId = new Map<string, SnapshotJob>();
          for (const j of snap.jobs) byId.set(j.job_id, j);
          for (const j of prev) {
            if (!byId.has(j.job_id)) byId.set(j.job_id, j);
          }
          return Array.from(byId.values());
        });
      })
      .catch(() => {
        /* leave prior jobs in place — WS updates still apply */
      });
    return () => {
      cancelled = true;
    };
  }, [latestSnapshotId, reconnectTick, snapshotRefreshTick]);

  const catalogByKey = useMemo(() => {
    return packageCatalogIndex(catalog);
  }, [catalog]);
  // A workflow read can finish after the catalog request. Hydrate with the
  // current inventory, including imports opened before packs have arrived.
  const latestCatalogByKey = useRef(catalogByKey);
  latestCatalogByKey.current = catalogByKey;

  // ``pendingRemeasureRef`` is declared up here (before every useEffect
  // that seeds it) so its scope covers both the catalog-refresh effect
  // below and the ``fromGraph`` hydrator further down. Drained by the
  // effect that calls ``updateNodeInternals`` — see the block comment
  // there for the failure mode this backstops.
  const pendingRemeasureRef = useRef<string[]>([]);

  // Last wire graph handed to ``fromGraph`` — retained so a subsequent
  // catalog refresh can re-hydrate any nodes that were dropped because
  // their pack wasn't in the catalog on first pass. Seeing this in the
  // wild: a tab that opened before a freshly-shipped pack landed in the
  // compute node's inventory silently drops those nodes at fromGraph;
  // the edges attached to them then disappear from ReactFlow's internal
  // graph. When ``packs_updated`` -> ``node_online`` broadcast fills
  // the catalog moments later, the effect below re-runs fromGraph with
  // this ref's wire and the dropped nodes + their edges come back.
  const lastHydratedWireRef = useRef<WorkflowGraph | null>(null);

  // Refresh AlgorithmNode.data.pack when the catalog changes so signatures
  // stay accurate after a pack edit.
  //
  // Identity preservation is load-bearing here. ``refreshCatalog`` fires on
  // every WS ``node_online`` / ``node_offline`` (App.tsx:345), which mints
  // fresh CatalogPack objects even when nothing structurally changed. If
  // this effect naively creates a new node identity for every pack lookup,
  // xyflow's ``adoptUserNodes`` re-inits the internal node and — if the
  // browser's ResizeObserver hasn't ticked yet — resets ``handleBounds`` to
  // undefined, silently dropping every edge attached to those handles. See
  // the block comment above ``pendingRemeasureRef`` for the full sequence;
  // the user hit this as "刷新后中间的连线都没了". Guard by comparing
  // ``manifest_hash`` (the manifest's SHA — a stable content id): unchanged
  // hash means the exec / inputs / outputs shape is identical, so there's
  // no reason to churn identity, and any node_ids drift for the "open in
  // source" fallback is acceptably stale. When the hash DOES change (real
  // pack edit), we churn AND seed ``pendingRemeasureRef`` so the effect
  // below re-parses handle positions for the affected nodes.
  useEffect(() => {
    const graph = lastHydratedWireRef.current;
    const graphNodes = new Map(graph?.nodes.map(node => [node.id, node]) ?? []);
    setNodes((current) => {
      const remeasure: string[] = [];
      const next = current.map((n) => {
        const data = algorithmDataForNode(n);
        if (!data || isIfName(data.pack.name)) return n;
        const key = `${data.pack.name}@${data.pack.version}`;
        const fresh = catalogByKey.get(key);
        const graphNode = graphNodes.get(n.id);
        const ownBaseline = graphNode && !data.replacementBaseline
          ? replacementBaselineFromGraph(data.pack, graphNode.port_types, graphNode.arrayed_toggle, fresh?.arrayable)
          : null;
        // A locally installed exact package identity is an authoritative full
        // contract, even when old graph JSON predates ``port_types``. Unlike
        // connection inference it remains safe for fan-out: ``samePorts``
        // compares the whole declaration including ``arrayable``.
        const catalogBaseline = graphNode && fresh?.manifest_hash ? fresh : null;
        const connectionInferred = graph && graphNode && !ownBaseline && !catalogBaseline && !data.replacementBaseline
          && replacementCandidatesFromConnections(graphNode.id, graph, catalog).length > 0;
        const replacementBaseline = catalogBaseline ?? ownBaseline ?? data.replacementBaseline
          // The current pack is only an identity/parameter carrier here. The
          // candidate filter below verifies the graph's observed interfaces.
          ?? (connectionInferred ? data.pack : undefined);
        const replacementMode = ownBaseline || catalogBaseline || data.replacementMode === 'strict' ? 'strict'
          : connectionInferred ? 'connections' : data.replacementMode;
        const replacementBasis = ownBaseline ? undefined : catalogBaseline ? `依据本机 ${fresh!.name}@${fresh!.version} 的完整 I/O 声明` : connectionInferred ? '基于图上已使用的连线/内联输入推断（弱保证：未使用端口未验证）' : data.replacementBasis;
        const refreshesPack = Boolean(fresh && (fresh.manifest_hash !== data.pack.manifest_hash || fresh.type_generation !== data.pack.type_generation));
        if (!refreshesPack && replacementBaseline === data.replacementBaseline && replacementBasis === data.replacementBasis) {
          return n;
        }
        if (refreshesPack) remeasure.push(n.id);
        return { ...n, data: { ...n.data, ...(fresh ? {pack: fresh} : {}), replacementBaseline, replacementBasis, replacementMode } };
      });
      if (remeasure.length > 0) {
        pendingRemeasureRef.current = [
          ...pendingRemeasureRef.current,
          ...remeasure,
        ];
      }
      return next;
    });
  }, [catalogByKey, setNodes]);

  // Compute-node lookup keyed by node_id. Shared with AlgorithmNode via
  // ``CanvasContext`` — deliberately NOT baked into per-node ``data``
  // because a WS-triggered compute-nodes refresh would then force every
  // node object to be recreated. That churn used to race with the
  // initial ResizeObserver measurement pass: xyflow's ``adoptUserNodes``
  // resets ``handleBounds`` for any userNode without ``measured``, and
  // if the reset landed before the browser had measured the DOM, edges
  // attached to those handles silently disappeared (only nodes whose
  // dimensions later changed — e.g. drawer open/close — recovered on
  // the next resize tick). Context reads stay fresh without touching
  // node identities. See ``canvas/CanvasContext.ts``.
  const updateNodeParams = useCallback((nodeId: string, patch: Record<string, unknown>) => {
    setNodes(current => current.map(node => {
      if (node.id !== nodeId || (node.data as ViewNodeData).kind === "view" || commentNodeData(node.data)) return node;
      const data = node.data as AlgorithmNodeData;
      return { ...node, data: { ...data, params: mergeParameterPatch(data.pack, data.params ?? {}, patch) } };
    }));
  }, [setNodes]);

  const updateParameterBinding = useCallback((nodeId: string, name: string, variable: string | null) => {
    setNodes(current => current.map(node => {
      if (node.id !== nodeId || !algorithmNodeData(node.data)) return node;
      const data = node.data as AlgorithmNodeData;
      const bindings = {...data.param_bindings};
      if (variable === null) delete bindings[name]; else bindings[name] = variable;
      return {...node, data: {...data, param_bindings: bindings}};
    }));
  }, [setNodes]);

  const updateInlineValue = useCallback((nodeId: string, port: string, value: unknown) => {
    if (viewingSnapshot) return;
    setNodes(current => current.map(node => {
      if (node.id !== nodeId || (node.data as ViewNodeData).kind === "view" || commentNodeData(node.data)) return node;
      const data = node.data as AlgorithmNodeData;
      return { ...node, data: { ...data, port_values: { ...data.port_values, [port]: value } } };
    }));
  }, [setNodes, viewingSnapshot]);

  const updateCommentNodeText = useCallback((nodeId: string, comment: string | null) => {
    if (viewingSnapshot) return;
    setNodes(current => current.map(node => {
      if (node.id !== nodeId || !commentNodeData(node.data)) return node;
      const normalized = normalizeNodeComment(comment);
      if ((node.data.comment ?? null) === normalized) return node;
      return { ...node, data: { ...node.data, comment: normalized } };
    }));
  }, [setNodes, viewingSnapshot]);

  const [inputFocusRequest, setInputFocusRequest] = useState(0);
  const inspectInput = useCallback((nodeId: string, port: string) => {
    setNodes(current => current.map(node => ({ ...node, selected: node.id === nodeId })));
    setRightTab("inspector");
    setInputFocusRequest(value => value + 1);
    // Selection mounts the Inspector on the next render; wait for its field.
    let attempts = 0;
    const focus = () => {
      const rows = document.querySelectorAll<HTMLElement>("[data-inline-port]");
      const row = Array.from(rows).find(el => el.dataset.inlinePort === port && el.getClientRects().length);
      if (row) {
        row.scrollIntoView({ block: "nearest" });
        row.querySelector<HTMLElement>("input, textarea, button")?.focus({ preventScroll: true });
      } else if (++attempts < 10) requestAnimationFrame(focus);
    };
    requestAnimationFrame(focus);
  }, [setNodes]);

  const computeNodesById = useMemo<Record<string, ComputeNode>>(() => {
    const out: Record<string, ComputeNode> = {};
    for (const cn of computeNodes) out[cn.node_id] = cn;
    return out;
  }, [computeNodes]);

  // Node cards are disambiguated relative to this workflow, not the whole
  // catalog: only packs visible together need their scopes shown.
  // Key on pack names so runtime-only setNodes updates never invalidate CanvasContext.
  const packNamesKey = useMemo(
    () => nodes.map(node => (node.data as AlgorithmNodeData).pack?.name ?? "").join("\0"),
    [nodes],
  );
  const packDisplayName = useMemo(
    () => packDisplayNames(packNamesKey ? packNamesKey.split("\0").filter(Boolean) : []),
    [packNamesKey],
  );

  // Reject only prerequisites which are already known to be unavailable in
  // the current canvas projection.  This is deliberately a client-side
  // fast-path: the dispatcher remains the authority because another browser
  // may change the graph between this render and a click.
  //
  // Keep this derived from canvasJobs, the same projection that produces
  // runtimeByGraphNode and Recent Jobs.  Using a second jobs cache here would
  // recreate the old "card says one thing, jobs list another" race.
  const upstreamBlockerRef = useRef<Record<string, string>>({});
  const upstreamBlockerByNode = useMemo<Record<string, string>>(() => {
    const blockers: Record<string, string> = hydrating
      ? {}
      : computeUpstreamBlockers({
          nodes,
          edges,
          runtimeByGraphNode,
          canvasJobs,
          routing: effectiveConditionalRouting,
          packDisplayName,
        });
    const prev = upstreamBlockerRef.current;
    const keys = Object.keys(blockers);
    if (keys.length === Object.keys(prev).length && keys.every(k => prev[k] === blockers[k])) {
      return prev;
    }
    upstreamBlockerRef.current = blockers;
    return blockers;
  }, [canvasJobs, effectiveConditionalRouting, edges, hydrating, nodes, packDisplayName, runtimeByGraphNode]);

  // Explicit, persisted navigation mode shared with local wheel owners.
  const [trackpadNavigation, setTrackpadNavigation] = useState(() => {
    try { return window.localStorage.getItem("hololab.canvas.trackpadNavigation") === "true"; }
    catch { return false; }
  });
  useEffect(() => {
    try { window.localStorage.setItem("hololab.canvas.trackpadNavigation", String(trackpadNavigation)); }
    catch { /* Keep the mode usable for this visit when storage is disabled. */ }
  }, [trackpadNavigation]);

  // Downstream-to-upstream preview load order derived from the current
  // workflow DAG. Consumed via ref during handle hydration so cosmetic node
  // drags never re-fetch already-loaded handles, while live graph edits still
  // reprioritize any still-queued handle/summary fetches dynamically.
  const prevPreviewOrderRef = useRef<ReturnType<typeof computePreviewNodeOrder> | null>(null);
  const previewNodeOrder = useMemo(() => {
    const sourceNodes = nodes.length > 0
      ? nodes.map((n) => ({
        id: n.id,
        kind: (n.data as ViewNodeData).kind === "view" ? "view" : commentNodeData(n.data) ? "comment" : "algorithm",
        position: n.position,
        previewOpen: Boolean(previewOpenByGraphNode[n.id]),
      }))
      : (lastHydratedWireRef.current?.nodes ?? []).map((gn) => ({
        id: gn.id,
        kind: isViewGraphNode(gn) ? "view" : isCommentGraphNode(gn) ? "comment" : "algorithm",
        position: gn.position,
        previewOpen: Boolean(previewOpenByGraphNode[gn.id] ?? gn.preview_open),
      }));
    const sourceEdges = nodes.length > 0
      ? edges
      : (lastHydratedWireRef.current?.edges ?? []);
    const next = computePreviewNodeOrder(sourceNodes, sourceEdges);
    const prev = prevPreviewOrderRef.current;
    if (
      prev &&
      prev.rankByNodeId.size === next.rankByNodeId.size &&
      Array.from(next.rankByNodeId.entries()).every(([id, rank]) => prev.rankByNodeId.get(id) === rank)
    ) {
      return prev;
    }
    prevPreviewOrderRef.current = next;
    return next;
  }, [nodes, edges, previewOpenByGraphNode]);
  const previewNodeOrderRef = useRef(previewNodeOrder);
  previewNodeOrderRef.current = previewNodeOrder;

  useEffect(() => {
    if (viewingSnapshot) return;
    const entries: Array<[string, number]> = [];
    for (const job of canvasJobs) {
      const gnid = job.graph_node_id;
      if (!gnid) continue;
      const isShard = job.parent_job_id != null && job.shard_element_id != null;
      const priority = previewWorkPriority(
        { graphNodeId: gnid, elementId: isShard ? (job.shard_element_id ?? undefined) : undefined },
        previewNodeOrder,
      );
      for (const handleId of Object.values(job.output_handles ?? {})) {
        entries.push([handleId, priority]);
      }
    }
    setActiveHandlePriorities(entries);
  }, [viewingSnapshot, canvasJobs, previewNodeOrder]);

  const canvasContextValue = useMemo(
    () => ({
      workflow_id: workflowId,
      workflow_name: workflowName || "untitled",
      computeNodesById,
      deviceBindings: workflowDevices.state?.bindings,
      packDisplayName,
      hydrating,
      trackpadNavigation,
      dispatch_snapshot_id: viewingSnapshot?.snapshot_id ?? latestSnapshotId,
      pinnedParams, variables,
      onBindingChange: updateParameterBinding,
      onParamsChange: updateNodeParams,
      onInlineValueChange: updateInlineValue,
      onInspectInput: inspectInput,
      onCommentNodeChange: updateCommentNodeText,
      onRefreshIfSelection: viewingSnapshot ? undefined : onRefreshIfSelection,
      ifRefreshingByNode: cases.ifRefreshingByNode,
      viewer_view: viewerView,
      viewer_view_loaded: viewerViewLoaded,
      viewer_view_managed: viewerViewManaged,
      setViewerDefault: setWorkflowViewerDefault,
      previewLoadRankByNodeId: previewNodeOrder.rankByNodeId,
    }),
    [workflowId, workflowName, computeNodesById, workflowDevices.state?.bindings, packDisplayName, hydrating, trackpadNavigation, viewingSnapshot, latestSnapshotId, pinnedParams, variables, updateParameterBinding, updateNodeParams, updateInlineValue, inspectInput, updateCommentNodeText, onRefreshIfSelection, cases.ifRefreshingByNode, viewerView, viewerViewLoaded, viewerViewManaged, setWorkflowViewerDefault, previewNodeOrder],
  );

  // Push job runtime + resolved previews + previewOpen into each node's
  // data. This drives the status badge, expand caret, and inline preview
  // surface. Nodes whose relevant fields haven't changed keep their
  // identity so xyflow doesn't have to re-adopt them (see the
  // ``handleBounds``-reset failure mode above).
  const outputHandleIdsByGraphNodeRef = useRef<Record<string, Record<string, string>>>({});
  const outputHandleIdsByGraphNode = useMemo(() => {
    // canvas-state already tells us the selected historical handle ids. Pass
    // them to ports before preview metadata arrives so batched facts can paint
    // type/dimension evidence on the first canvas frame.
    const byGraphNode: Record<string, Record<string, string>> = {};
    for (const job of canvasJobs) {
      if (!job.graph_node_id || byGraphNode[job.graph_node_id] || !job.output_handles) continue;
      byGraphNode[job.graph_node_id] = job.output_handles;
    }
    const previous = outputHandleIdsByGraphNodeRef.current;
    let changed = Object.keys(previous).length !== Object.keys(byGraphNode).length;
    const stable: Record<string, Record<string, string>> = {};
    for (const [nodeId, handles] of Object.entries(byGraphNode)) {
      const prior = previous[nodeId];
      const same = prior && Object.keys(prior).length === Object.keys(handles).length
        && Object.entries(handles).every(([port, handle]) => prior[port] === handle);
      stable[nodeId] = same ? prior : handles;
      if (!same) changed = true;
    }
    outputHandleIdsByGraphNodeRef.current = changed ? stable : previous;
    return outputHandleIdsByGraphNodeRef.current;
  }, [canvasJobs]);
  const visibleShardHandles = useMemo(() => new Set(canvasJobs
    .filter(job => job.parent_job_id)
    .flatMap(job => Object.values(job.output_handles ?? {}))), [canvasJobs]);
  useEffect(() => {
    setNodes((current) => {
      const nodeById = new Map(current.map((item) => [item.id, item]));
      return current.map((n) => {
        if (commentNodeData(n.data)) return n;
        if ((n.data as ViewNodeData).kind === "view") {
          const edge = edges.find((e) => e.target === n.id && e.targetHandle === "in");
          const resolved = edge
            ? resolveEffectiveEdgeSource({
                source: edge.source,
                sourceHandle: edge.sourceHandle ?? "",
                nodeById,
                edges,
                routing: effectiveConditionalRouting,
              })
            : null;
          const srcNode = resolved?.status === "resolved" ? resolved.nodeId : edge?.source;
          const srcPort = resolved?.status === "resolved" ? resolved.port : (edge?.sourceHandle ?? "");
          const preview = edge && srcNode ? previewsByGraphNode[srcNode]?.[srcPort] : undefined;
          const target = edge && srcNode && preview && preview.handle_id === outputHandleIdsByGraphNode[srcNode]?.[srcPort] ? preview : null;
          if ((n.data as ViewNodeData).target === target) return n;
          return { ...n, data: { ...n.data, target } };
        }
        const d = n.data as AlgorithmNodeData;
        const outputHandleIds = outputHandleIdsByGraphNode[n.id];
        const rt = runtimeByGraphNode[n.id];
        const candidatePreviews = previewsByGraphNode[n.id];
        const pv = candidatePreviews && Object.entries(candidatePreviews).every(
          ([port, preview]) => preview.handle_id === outputHandleIds?.[port],
        ) ? candidatePreviews : undefined;
        const candidateShards = previewShardsByGraphNode[n.id];
        const ps = candidateShards && Object.values(candidateShards).every(shards =>
          shards.every(shard => visibleShardHandles.has(shard.handle_id)),
        ) ? candidateShards : undefined;
        const pl = previewLoadingByGraphNode[n.id];
        const pf = previewFactsPendingByGraphNode[n.id];
        const pff = previewFactsFailedByGraphNode[n.id];
        const pfa = previewFactsByGraphNode[n.id];
        const pe = previewLoadErrorsByGraphNode[n.id];
        const nv = cases.caseScoped ? undefined : nodeViewerFramesByGraphNode[n.id];
        const pr = previewRefreshByGraphNode[n.id] ?? 0;
        const po = previewOpenByGraphNode[n.id] ?? null;
        const ub = upstreamBlockerByNode[n.id];
        // Value-level runtime compare so a WS update that keeps a node's
        // aggregate state unchanged doesn't mint a new node identity —
        // xyflow's adoptUserNodes would otherwise reset handleBounds and
        // drop edges (see canvas/CanvasContext.ts for the failure mode).
        // runtimeByGraphNode is a fresh useMemo output on every WS
        // update so reference equality alone would churn every node.
        if (
          runtimeEqual(rt, d.runtime) &&
          ub === d.upstreamBlocker &&
          pv === d.previews &&
          outputHandleIds === d.outputHandleIds &&
          ps === d.previewShards &&
          pl === d.previewLoadingPorts &&
          pf === d.previewFactsPendingPorts &&
          pff === d.previewFactsFailedPorts &&
          pfa === d.previewFacts &&
          pe === d.previewLoadErrors &&
          nv === d.nodeViewerFrames &&
          pr === (d.previewRefreshToken ?? 0) &&
          po === (d.previewOpen ?? null)
        ) {
          return n;
        }
        return {
          ...n,
          data: {
            ...n.data,
            runtime: rt,
            upstreamBlocker: ub,
            previews: pv,
            outputHandleIds,
            previewShards: ps,
            previewLoadingPorts: pl,
            previewFactsPendingPorts: pf,
            previewFactsFailedPorts: pff,
            previewFacts: pfa,
            previewLoadErrors: pe,
            nodeViewerFrames: nv,
            previewRefreshToken: pr,
            previewOpen: po,
          },
        };
      });
    });
  }, [
    effectiveConditionalRouting,
    runtimeByGraphNode,
    upstreamBlockerByNode,
    previewsByGraphNode,
    previewShardsByGraphNode,
    visibleShardHandles,
    cases.caseScoped,
    previewLoadingByGraphNode,
    previewFactsPendingByGraphNode,
    previewFactsFailedByGraphNode,
    previewFactsByGraphNode,
    previewLoadErrorsByGraphNode,
    nodeViewerFramesByGraphNode,
    previewRefreshByGraphNode,
    previewOpenByGraphNode,
    outputHandleIdsByGraphNode,
    edges,
    setNodes,
  ]);

  // Bridge the AlgorithmNode's expand caret (fires a DOM CustomEvent) back
  // into App-level state. We do it this way because xyflow's nodeTypes
  // registry doesn't take callback props — using an event keeps
  // AlgorithmNode a pure renderer that reads from data.
  useEffect(() => {
    const onToggle = (evt: Event) => {
      const detail = (evt as CustomEvent<PreviewToggleDetail>).detail;
      setPreviewOpenByGraphNode((prev) => ({
        ...prev,
        [detail.graph_node_id]: detail.port_name,
      }));
      // preview_open is part of toGraph, so the same WS element patch
      // channel persists it without a separate DB-draft cosmetic write.
    };
    window.addEventListener(PREVIEW_TOGGLE_EVENT, onToggle);
    return () => window.removeEventListener(PREVIEW_TOGGLE_EVENT, onToggle);
  }, []);

  // Bridge the preview placeholder's "run this node" button. Uses the
  // V8 Continue-or-Fork dispatch endpoint — no new semantics: if the
  // graph node has no artifact yet in the latest snapshot the server
  // Continues; otherwise it Forks. When no workflow is loaded (fresh
  // palette drop, no save yet) we reject so the placeholder can show
  // an error instead of silently doing nothing.
  useEffect(() => {
    initRunTiming();
    const onRun = (evt: Event) => {
      const detail = (evt as CustomEvent<RunNodeDetail>).detail;
      // Ack the event synchronously so ``dispatchRunNode`` can tell "no
      // listener registered" (would silently hang) from "listener took
      // over but the fetch is still pending". See RunNodeDetail.handled.
      detail.handled = true;
      const runCaseNode = caseNodeRunnerRef.current;
      if (runCaseNode) {
        void runCaseNode(detail.graph_node_id, () => saveRecipeRef.current(), {
          inputAt: detail.input_at,
          setTimeoutHandler: callback => { detail.onTimeout = callback; },
        }).then(
          () => detail.resolve(),
          error => detail.reject(error instanceof Error ? error.message : String(error)),
        );
        return;
      }
      const {
        graph_node_id,
        optimistic_job_id,
        algorithm_name,
        algorithm_version,
        input_at,
        resolve,
        reject,
      } = detail;
      const wid = workflowIdRef.current;
      if (!wid) {
        reject("save the workflow first (no workflow_id yet)");
        return;
      }
      if (dispatchInFlightByGraphNodeRef.current.has(graph_node_id) ||
          Object.values(currentJobsRef.current).some(job => job.graph_node_id === graph_node_id &&
            (job as RecentJobRow & {workflow_id?: string}).workflow_id === wid &&
            ["pending", "assigned", "running", "orphaned"].includes(job.state))) {
        // A second bridge event owns no request.  Resolving it keeps auxiliary
        // controls quiet while the original request remains authoritative.
        resolve();
        return;
      }
      dispatchInFlightByGraphNodeRef.current.add(graph_node_id);
      const timingOperation = startRunTiming(wid, graph_node_id, input_at);
      if (timingOperation) {
        detail.onTimeout = () => reportRunTiming(timingOperation, "timeout", {
          ui_timeout_ms: performance.now() - input_at,
        });
      }
      // The browser owns this acknowledgement, so render it before starting
      // any save/prepare work. It is intentionally not a canvas runtime job.
      optimisticJobByGraphNodeRef.current[graph_node_id] = optimistic_job_id;
      setJobsById((prev) => ({
        ...prev,
        [optimistic_job_id]: {
          job_id: optimistic_job_id,
          algorithm_name,
          algorithm_version,
          graph_node_id,
          state: "pending",
          progress: null,
          created_ts: Date.now() / 1000,
          updated_ts: Date.now() / 1000,
          fail_reason: null,
          ...( { workflow_id: wid } as object),
        } as RecentJobRow,
      }));
      // Guard against ``dispatchNode`` throwing synchronously (URL
      // construction, non-fetch network stacks): without this, the
      // promise would never resolve and the caller's button would hang
      // until the dispatchRunNode timeout kicks in.
      try {
        const handlerStartedAt = performance.now();
        const clickedEpoch = Date.now() / 1000;
        // ``input_at`` is captured on the node button's pointerdown (or click
        // for keyboard activation), before a busy main thread can delay React
        // and this App-level CustomEvent handler. Chromium event.timeStamp and
        // performance.now() share the high-resolution time origin.
        const clickedAt = input_at;
        // Saving is the revision boundary for a preparation token. After a
        // dirty save, prepare the server's persisted draft rather than a
        // client-side reconstruction: persistence moves local bindings out of
        // the graph, so the server draft is the exact token revision.
        const saveStartedAt = performance.now();
        saveRecipeRef.current().then(async () => {
          const saveCompletedAt = performance.now();
          const result = await dispatchNode(wid, graph_node_id, { timing: timingOperation });
          const dispatchedAt = performance.now();
          // Chromium DevTools exposes this as a DOM event and console record.
          // It intentionally has no workflow content or input paths, only
          // timings, so an operator can correlate the perceived click delay
          // with Network without leaking a recipe into logs.
          const timing = {
            graph_node_id,
            input_delay_ms: Math.max(0, handlerStartedAt - clickedAt),
            click_to_save_ms: saveCompletedAt - clickedAt,
            save_duration_ms: saveCompletedAt - saveStartedAt,
            ...result.client_timing,
            click_to_dispatch_response_ms: dispatchedAt - clickedAt,
          };
          reportRunTiming(timingOperation, "summary", {
            job_id: result.job_id, outcome: "accepted",
            input_delay_ms: timing.input_delay_ms,
            click_to_save_ms: timing.click_to_save_ms,
            save_duration_ms: timing.save_duration_ms,
            preparation_ms: timing.preparation_ms,
            attempts: timing.preparation_attempts,
            dispatch_request_ms: timing.dispatch_request_ms,
            stale_retry: timing.stale_retry,
            click_to_dispatch_response_ms: timing.click_to_dispatch_response_ms,
          });
          console.info("[hololab dispatch timing]", timing);
          window.dispatchEvent(new CustomEvent("hololab-dispatch-timing", { detail: timing }));
          return result;
        }).then(
          (result) => {
            dispatchInFlightByGraphNodeRef.current.delete(graph_node_id);
            // The gateway persisted this in-flight state before returning.
            // Seed it only when the earlier WS frame has not already staged
            // a newer state; this avoids a REST/WS ordering regression from
            // RUNNING back to ASSIGNED.
            let staged = stagedJobUpdatesBySnapshotRef.current.get(result.snapshot_id);
            if (!staged) {
              staged = new Map();
              stagedJobUpdatesBySnapshotRef.current.set(result.snapshot_id, staged);
            }
            if (!staged.has(result.job_id)) {
              staged.set(result.job_id, {
                job_id: result.job_id,
                state: result.state,
                workflow_id: wid,
                algorithm_name: result.algorithm_name,
                algorithm_version: result.algorithm_version,
                graph_node_id: result.graph_node_id,
                snapshot_id: result.snapshot_id,
              });
            }
            // ``jobsById`` powers Recent jobs, while ``canvasJobs`` powers
            // the node dot. Seed both from this same persisted response.
            // Waiting for /analyze made the node lose its optimistic blue
            // state although Recent jobs already knew the accepted job.
            const accepted = staged.get(result.job_id)!;
            const acceptedCanvasJob: CanvasJob = {
              ...mergeSnapshotJobUpdate([], accepted)[0],
              snapshot_id: result.snapshot_id,
            };
            setCanvasJobs((prev) => [
              // This is the current generation for this graph node. Exclude
              // old parents/shards until authoritative analysis catches up.
              ...prev.filter((job) => job.graph_node_id !== graph_node_id),
              acceptedCanvasJob,
            ]);
            // REST is the initiating tab's authoritative acknowledgement.
            // Do not make Recent jobs depend on a later WS frame: a fork can
            // switch snapshots while that frame is in flight, and an early
            // RUNNING/DONE frame used to be the first chance this row appeared.
            setJobsById((prev) => {
              const optimistic = optimisticJobByGraphNodeRef.current[graph_node_id];
              delete optimisticJobByGraphNodeRef.current[graph_node_id];
              const withoutOptimistic = optimistic
                ? Object.fromEntries(Object.entries(prev).filter(([id]) => id !== optimistic))
                : prev;
              const existing = withoutOptimistic[result.job_id];
              const now = Date.now() / 1000;
              const row: RecentJobRow = {
                ...(existing ?? {
                  job_id: result.job_id,
                  algorithm_name: result.algorithm_name,
                  algorithm_version: result.algorithm_version,
                  graph_node_id: result.graph_node_id,
                  created_ts: now,
                  progress: null,
                  updated_ts: now,
                  fail_reason: null,
                }),
                state: result.state,
                updated_ts: now,
              };
              (row as unknown as { workflow_id?: string }).workflow_id = wid;
              return { ...withoutOptimistic, [result.job_id]: row };
            });
            // Set the ref in the same synchronous turn as the seed: WS
            // frames from the new snapshot can now merge directly before
            // React commits the snapshot switch.
            latestSnapshotIdRef.current = result.snapshot_id;
            setLatestSnapshotJobs(() =>
              Array.from(staged.values()).reduce(mergeSnapshotJobUpdate, [] as SnapshotJob[]),
            );
            if (!caseScopeRef.current) resetNodeViewerForRun(graph_node_id, result.job_id);
            setLatestSnapshotId(result.snapshot_id);
            // Explicit dispatch refresh must bypass the cold-load hydration skip.
            seededSnapshotIdRef.current = null;
            setSnapshotRefreshTick(t => t + 1);
            setRunsPanelRefreshToken((t) => t + 1);
            resolve();
          },
          async (err: Error) => {
            reportRunTiming(timingOperation, "summary", { outcome: "unknown" });
            dispatchInFlightByGraphNodeRef.current.delete(graph_node_id);
            const optimistic = optimisticJobByGraphNodeRef.current[graph_node_id];
            delete optimisticJobByGraphNodeRef.current[graph_node_id];
            if (optimistic) setJobsById((prev) => {
              const next = { ...prev };
              delete next[optimistic];
              return next;
            });
            // A lost response, an old tab, a client dispatch timeout on a slow
            // Fork, or an earlier rapid duplicate can reach the gateway after
            // this node was accepted. Reconcile by authoritative job state so
            // work that actually started (or already finished) on the gateway
            // is adopted onto the canvas instead of leaving the node grey.
            let activeJobId: string | undefined;
            const shouldReconcile =
              (err instanceof ApiError && err.status === 409) ||
              !(err instanceof ApiError);
            if (shouldReconcile) {
              const jobs = await getRecentJobs().catch(() => []);
              const isConflict = err instanceof ApiError && err.status === 409;
              activeJobId = jobs
                .filter(job => job.workflow_id === wid && job.graph_node_id === graph_node_id
                  && (
                    ["pending", "assigned", "running", "orphaned"].includes(String(job.state)) ||
                    (!isConflict && String(job.state) === "done" && Number(job.created_ts) >= clickedEpoch - 2)
                  ))
                .sort((a, b) => Number(b.created_ts) - Number(a.created_ts))
                .map(job => String(job.job_id))[0];
            }
            if (activeJobId) {
              try {
                const active = await getJob(activeJobId);
                if (active.workflow_id === wid && active.graph_node_id === graph_node_id && active.snapshot_id) {
                  const adopted: CanvasJob = {
                    ...active,
                    workflow_id: wid,
                    graph_node_id,
                    snapshot_id: active.snapshot_id,
                  };
                  setCanvasJobs((prev) => [
                    ...prev.filter((job) => job.graph_node_id !== graph_node_id),
                    adopted,
                  ]);
                  setJobsById((prev) => ({
                    ...prev,
                    [active.job_id]: {
                      job_id: active.job_id,
                      algorithm_name: active.algorithm_name,
                      algorithm_version: active.algorithm_version,
                      graph_node_id,
                      state: active.state,
                      progress: active.progress,
                      created_ts: active.created_ts,
                      updated_ts: active.updated_ts,
                      fail_reason: active.fail_reason,
                      workflow_id: wid,
                    } as RecentJobRow,
                  }));
                  latestSnapshotIdRef.current = active.snapshot_id;
                  setLatestSnapshotId(active.snapshot_id);
                  resetNodeViewerForRun(graph_node_id, active.job_id);
                  setSnapshotRefreshTick((tick) => tick + 1);
                  showToast({ tone: "success", message: "该节点已在运行，已接管其进度" });
                  resolve();
                  return;
                }
              } catch {
                // Preserve the original dispatch error if the job vanished or
                // cannot be read; it is safer than inventing a runtime state.
              }
            }
            reject(err?.message || "dispatch failed");
          },
        );
      } catch (err) {
        dispatchInFlightByGraphNodeRef.current.delete(graph_node_id);
        reject(err instanceof Error ? err.message : String(err));
      }
    };
    window.addEventListener(RUN_NODE_EVENT, onRun);
    return () => window.removeEventListener(RUN_NODE_EVENT, onRun);
  }, [resetNodeViewerForRun]);

  // Mirror workflowId into a ref so the toggle listener (registered
  // once at mount) can read the current value without re-registering.
  useEffect(() => {
    workflowIdRef.current = workflowId;
  }, [workflowId]);

  // Workflow-scoped jobs feed the RecentJobsPanel and summary chip.
  const workflowJobs = useMemo<RecentJobRow[]>(() => {
    if (viewingSnapshot?.case_id || cases.caseScoped) return (viewingSnapshot?.jobs ?? cases.canvasJobs).map(job => ({
      ...job,
      workflow_id: workflowId,
      created_ts: job.created_ts ?? 0,
      updated_ts: job.updated_ts ?? 0,
      progress: job.progress ?? null,
      fail_reason: job.fail_reason ?? null,
    })).sort((a, b) => b.created_ts - a.created_ts);
    const all = Object.values(jobsById);
    const scoped = workflowId
      ? all.filter(
          (j) =>
            (j as unknown as { workflow_id?: string }).workflow_id === workflowId,
        )
      : all;
    return scoped.sort((a, b) => b.created_ts - a.created_ts);
  }, [jobsById, workflowId, cases.caseScoped, cases.canvasJobs, viewingSnapshot]);

  const runSummary = useMemo(() => summarise(workflowJobs), [workflowJobs]);

  // Build the type context once per graph change, never fetch during a drag.
  const connectionContext = useMemo(() => ({
    nodes: nodes.flatMap(n => {
      const d = algorithmDataForNode(n);
      return d ? [{ ...assemblyFields(d.assembly), ...constantFields(d.pack.name), ...ifFields(d.pack.name), ...portalFields(d.pack.name), id: n.id, algorithm_name: d.pack.name, algorithm_version: d.pack.version,
        position: n.position, params: omitEmptyOptionalPaths(d.pack.params, d.params ?? {}), port_values: (d as AlgorithmNodeData).port_values ?? {}, arrayed_toggle: d.arrayed_toggle,
        assigned_node_id: d.assigned_node_id, conditional: d.conditionalDecision ?? undefined }] : [];
    }),
    // Prefer on-canvas declarations for nodes with a frozen interface.
    catalogByKey: new Map([...catalogByKey, ...nodes.flatMap(n => {
      const d = algorithmDataForNode(n);
      return d ? [[`${d.pack.name}@${d.pack.version}`, d.pack] as const] : [];
    })]),
    edges: edges.map(e => ({ id: e.id, source: e.source, sourceHandle: e.sourceHandle ?? "",
      target: e.target, targetHandle: e.targetHandle ?? "" })),
  }), [nodes, edges, catalogByKey]);
  const viewIds = useMemo(() => new Set(nodes.filter(n => (n.data as ViewNodeData).kind === "view").map(n => n.id)), [nodes]);
  const checkConnection = useCallback((conn: Connection) => validateConnection(conn, connectionContext, viewIds), [connectionContext, viewIds]);
  const { onConnectEnd, recordVerdict } = useConnectionFeedback(checkConnection);
  const onConnect: OnConnect = useCallback(
    (conn: Connection) => {
      const verdict = checkConnection(conn);
      recordVerdict(verdict);
      if (!verdict.ok) {
        console.warn(`edge rejected: ${verdict.actual} → ${verdict.expected} incompatible`);
        return;
      }
      setNodes(ns => ns.map(n => {
        const d = algorithmDataForNode(n);
        if(n.id !== conn.target || !d?.assembly || d.assembly.type_anchor_slot) return n;
        return {...n, data: {...n.data, assembly: {...d.assembly, type_anchor_slot: conn.targetHandle}}};
      }));
      setEdges((es) =>
        addEdge(
          {
            ...conn,
            id: mintId("e"),
            animated: false,
            type: "typed",
            data: {},
          },
          // One atomic edge update: keep output fan-out, replace this input only.
          es.filter(e => e.target !== conn.target || e.targetHandle !== conn.targetHandle),
        ),
      );
    },
    [checkConnection, recordVerdict, setEdges],
  );

  // --- drop target: convert a dragged pack into a canvas node ----------
  const rfWrapper = useRef<HTMLDivElement>(null);
  const [rfInstance, setRfInstance] = useState<ReactFlowInstance | null>(null);

  // Explicit opt-in: smooth mouse wheels and trackpads can emit identical
  // event streams. Never change navigation based on delta magnitude/timing.
  useEffect(() => {
    if (!rfInstance || !trackpadNavigation) return;
    const onWheel = (event: WheelEvent) => {
      if (!event.target || keepsExistingWheelBehavior(event.target)) return;
      const flow = event.target instanceof Element && event.target.closest(".react-flow");
      if (!flow || !shouldPanWheel(trackpadNavigation, event)) return;

      event.preventDefault();
      event.stopImmediatePropagation();
      const viewport = rfInstance.getViewport();
      // Map scroll deltas 1:1 to viewport displacement. deltaMode only specifies
      // units (pixels, lines, pages); it never selects a navigation behaviour.
      const unitX = event.deltaMode === 1 ? 20 : event.deltaMode === 2 ? flow.clientWidth : 1;
      const unitY = event.deltaMode === 1 ? 20 : event.deltaMode === 2 ? flow.clientHeight : 1;
      void rfInstance.setViewport({
        ...viewport,
        x: viewport.x - event.deltaX * unitX,
        y: viewport.y - event.deltaY * unitY,
      });
    };
    window.addEventListener("wheel", onWheel, { capture: true, passive: false });
    return () => window.removeEventListener("wheel", onWheel, { capture: true });
  }, [rfInstance, trackpadNavigation]);

  const [fitInitialGraph, setFitInitialGraph] = useState(true);
  const [creationAnchor, setCreationAnchor] = useState<{ x: number; y: number } | null>(null);
  const [nodeMenu, setNodeMenu] = useState<{ nodeId: string; position: NodeMenuPosition } | null>(null);
  const closeCreationMenu = useCallback(() => setCreationAnchor(null), []);

  const focusCanvasNode = useCallback(
    (targetId: string) => {
      const target = nodesRef.current.find((n) => n.id === targetId);
      if (!target) return;
      setNodes((current) =>
        current.map((n) => ({
          ...n,
          selected: n.id === targetId,
        })),
      );
      if (rfInstance) {
        const w = (target.measured as { width?: number } | undefined)?.width ?? 200;
        const h = (target.measured as { height?: number } | undefined)?.height ?? 80;
        const zoom = Math.max(0.6, Math.min(1.5, rfInstance.getZoom()));
        rfInstance.setCenter(target.position.x + w / 2, target.position.y + h / 2, {
          zoom,
          duration: 240,
        });
      }
    },
    [rfInstance, setNodes],
  );

  const renamePortalIn = useCallback(
    (oldId: string, newId: string): { ok: boolean; error?: string } => {
      const res = renamePortalInCanvasState(nodesRef.current, edgesRef.current, oldId, newId);
      if (!res.ok) return res;
      if (newId === oldId) return { ok: true };
      const wire = lastHydratedWireRef.current;
      if (wire) {
        lastHydratedWireRef.current = {
          ...wire,
          nodes: wire.nodes.map((n) => {
            if (n.id === oldId) return { ...n, id: newId };
            if (isPortalOutGraphNode(n) && portalSourceIdFromParams(n.params) === oldId) {
              return { ...n, params: { ...(n.params ?? {}), [PORTAL_ID_PARAM]: newId } };
            }
            return n;
          }),
          edges: wire.edges.map((e) => ({
            ...e,
            source: e.source === oldId ? newId : e.source,
            target: e.target === oldId ? newId : e.target,
          })),
        };
      }
      setNodes(res.nodes);
      setEdges(res.edges);
      setNodeMenu((menu) => (menu && menu.nodeId === oldId ? { ...menu, nodeId: newId } : menu));
      requestAnimationFrame(() => updateNodeInternals(newId));
      return { ok: true };
    },
    [setNodes, setEdges, updateNodeInternals],
  );

  const createPortalOutput = useCallback(
    (portalInId: string) => {
      const sourceIn = nodesRef.current.find((n) => n.id === portalInId);
      if (!sourceIn) return;
      setFitInitialGraph(false);
      const existingIds = new Set(nodesRef.current.map((n) => n.id));
      const existingOutputs = referencingPortalOutputs(nodesRef.current, portalInId);
      const id = suggestPortalOutId(existingIds, portalInId);
      const position = {
        x: sourceIn.position.x + 280,
        y: sourceIn.position.y + existingOutputs.length * 104,
      };
      const pack = portalOutPresentation();
      const outNode: Node<AlgorithmNodeData> = {
        id,
        type: "algorithm",
        position,
        selected: true,
        data: {
          pack,
          assigned_node_id: null,
          params: { [PORTAL_ID_PARAM]: portalInId },
          ...({ arrayed_toggle: false, parallelism: 1 } as object),
        },
      };
      setNodes((current) =>
        current
          .map((n) => (n.selected ? { ...n, selected: false } : n))
          .concat(outNode),
      );
    },
    [setNodes],
  );

  // --- dynamic minZoom: fit the full node chain horizontally ----------
  const [dynamicMinZoom, setDynamicMinZoom] = useState<number>(0.05);
  const minZoomTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const computeMinZoom = useCallback(() => {
    if (!rfWrapper.current || nodes.length === 0) return;
    const vpWidth = rfWrapper.current.getBoundingClientRect().width;
    if (vpWidth <= 0) return;
    let xMin = Infinity, xMax = -Infinity;
    for (const n of nodes) {
      const w = (n.measured as { width?: number } | undefined)?.width ?? 200;
      if (n.position.x < xMin) xMin = n.position.x;
      if (n.position.x + w > xMax) xMax = n.position.x + w;
    }
    const contentWidth = xMax - xMin;
    if (!isFinite(contentWidth) || contentWidth <= 0) return;
    const fitWidth = (vpWidth - 40) / contentWidth;
    setDynamicMinZoom(Math.max(0.05, Math.min(0.5, fitWidth * 0.9)));
  }, [nodes]);

  const scheduleMinZoom = useCallback(() => {
    if (minZoomTimerRef.current) clearTimeout(minZoomTimerRef.current);
    minZoomTimerRef.current = setTimeout(computeMinZoom, 200);
  }, [computeMinZoom]);

  useEffect(() => { scheduleMinZoom(); }, [nodes, scheduleMinZoom]);

  useEffect(() => {
    const el = rfWrapper.current;
    if (!el) return;
    const ro = new ResizeObserver(scheduleMinZoom);
    ro.observe(el);
    return () => ro.disconnect();
  }, [scheduleMinZoom]);

  const onDragOver = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    e.dataTransfer.dropEffect = "copy";
  }, []);

  // Both palette drops and context-menu choices use the same viewport conversion
  // and node defaults. The menu retains the original screen anchor when clamped.
  const createNodeAtScreen = useCallback(
    (screen: { x: number; y: number }, choice: "view" | "comment" | { name: string; version: string }) => {
      if (!rfInstance || !rfWrapper.current) return;
      // Cancel the initial deferred fit when the first node is user-created.
      // Otherwise an empty workflow jumps away from the requested drop point.
      setFitInitialGraph(false);
      const position = rfInstance.screenToFlowPosition(screen);
      if (choice === "view") {
        setNodes((ns) => ns.concat({
          id: mintId("view"),
          type: "view",
          position,
          dragHandle: ".hl-view-drag-handle",
          data: { kind: "view", title: "visualize" },
        }));
        return;
      }
      if (choice === "comment") {
        setNodes((ns) => ns.concat({
          id: mintId("comment"),
          type: "comment",
          position,
          data: { kind: "comment", comment: null } as CommentNodeData,
        }));
        return;
      }
      const pack = choice && (
        isIfName(choice.name)
          ? ifPresentation()
          : isPortalInName(choice.name)
            ? portalInPresentation()
            : isPortalOutName(choice.name)
              ? portalOutPresentation()
              : catalogByKey.get(`${canonicalPackageName(choice.name)}@${choice.version}`)
      );
      if (!pack) return;
      const isBuiltinIf = isIfName(pack.name);
      const isBuiltinPortal = isPortalName(pack.name);
      const existingIds = new Set(nodesRef.current.map((n) => n.id));
      const nodeId = isPortalInName(pack.name)
        ? suggestPortalInId(existingIds)
        : isPortalOutName(pack.name)
          ? suggestPortalOutId(existingIds)
          : mintId("n");

      const node: Node<AlgorithmNodeData> = {
        id: nodeId,
        type: "algorithm",
        position,
        data: {
          pack,
          interface_snapshot: (isBuiltinIf || isBuiltinPortal) ? undefined : capturePersistedInterface(pack),
          assembly: pack.name === ASSEMBLE ? newAssembly() : undefined,
          device: (isBuiltinIf || isBuiltinPortal) ? undefined : "default",
          assigned_node_id: null,
          params: isPortalInName(pack.name) ? {} : initialParameters(pack),
          ...({ arrayed_toggle: false, parallelism: pack.parallelism ?? 1 } as object),
        },
      };
      setNodes((ns) => ns.concat(node));
    },
    [rfInstance, catalogByKey, setNodes],
  );

  const onDrop = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    const comment = e.dataTransfer.getData("application/hololab-comment");
    const view = e.dataTransfer.getData("application/hololab-view");
    const raw = e.dataTransfer.getData("application/hololab-pack");
    if (!raw && !view && !comment) return;
    createNodeAtScreen(
      { x: e.clientX, y: e.clientY },
      comment ? "comment" : view ? "view" : JSON.parse(raw),
    );
  }, [createNodeAtScreen]);

  const [replacementNodeId, setReplacementNodeId] = useState<string | null>(null);
  const replacementNode = nodes.find(node => node.id === replacementNodeId);
  const rawReplacementData = replacementNode ? algorithmDataForNode(replacementNode) : null;
  const replacementIdentityToken = JSON.stringify(lastHydratedWireRef.current?.nodes.find(n=>n.id === replacementNodeId));
  const [replacementEvidence, setReplacementEvidence] = useState<{nodeId:string; pending?:boolean; pack?:CatalogPack; reason?:string} | null>(null);
  useEffect(() => {
    if (!replacementNodeId || !workflowId) { setReplacementEvidence(null); return; }
    const graph = lastHydratedWireRef.current;
    const node = graph?.nodes.find(n => n.id === replacementNodeId);
    if (!node) { setReplacementEvidence(null); return; }
    const exact = catalogByKey.get(`${node.algorithm_name}@${node.algorithm_version}`);
    // Exact installed declarations remain the normal path. A pinned identity
    // must also agree; a reused version number cannot silently replace it.
    if (exact?.manifest_hash && (!node.code_identity || node.code_identity.sha256 === exact.code_sha256)) {
      const saved = readInterface(node,node.interface_snapshot);
      const reason = saved.reason ?? (saved.pack && (!samePorts(saved.pack,exact) || saved.pack.code_sha256 !== exact.code_sha256 || (saved.source?.kind === 'catalog' && saved.pack.manifest_hash !== exact.manifest_hash))
        ? '保存声明与本机精确版本的接口或代码身份冲突' : undefined);
      setReplacementEvidence(reason ? {nodeId:node.id,reason} : null); return;
    }
    let cancelled = false;
    setReplacementEvidence({nodeId:node.id,pending:true});
    void (async () => {
      const saved = readInterface(node,node.interface_snapshot);
      if (saved.reason) return {reason:saved.reason};
      const history = await recoverHistoricalInterface(workflowId,node,{runs:listWorkflowRuns,snapshot:getSnapshot,job:getJob});
      if (history.pack) {
        if (saved.pack && (saved.pack.manifest_hash !== history.pack.manifest_hash || saved.pack.code_sha256 !== history.pack.code_sha256 || !samePorts(saved.pack,history.pack))) return {reason:'保存声明与已运行历史接口冲突'};
        return history;
      }
      // A portable catalog snapshot can outlive jobs, but never overrides
      // contradictory evidence or an identity failure.
      if (saved.pack && saved.source?.kind === 'catalog' && history.reason === '此节点没有可验证的已运行历史接口声明') return {pack:saved.pack};
      return history;
    })().then(result => { if (!cancelled) setReplacementEvidence({nodeId:node.id,...result}); })
      .catch(error => { if (!cancelled) setReplacementEvidence({nodeId:node.id,reason:`历史声明读取失败：${String(error)}`}); });
    return () => { cancelled = true; };
  }, [replacementNodeId, workflowId, catalogByKey, replacementIdentityToken]);
  const activeEvidence = replacementEvidence?.nodeId === replacementNodeId ? replacementEvidence : null;
  const replacementData = rawReplacementData && activeEvidence
    ? {...rawReplacementData,replacementBaseline:activeEvidence.pack,replacementMode:'strict' as const}
    : rawReplacementData;

  const replacementRestricted = replacementData?.assembly || replacementData?.pack.name.startsWith("@builtin/");
  const connectionInferred = replacementData?.replacementMode === 'connections';
  const approvedReplacements = replacementNode && replacementData?.replacementBaseline && !replacementRestricted
    ? connectionInferred && lastHydratedWireRef.current
      ? replacementCandidatesFromConnections(replacementNode.id, lastHydratedWireRef.current, catalog)
      : replacementCandidates(replacementData.replacementBaseline, catalog)
    : [];
  const planReplacement = (pack: CatalogPack) => {
    if (!replacementNode || !replacementData || replacementRestricted || !catalog.includes(pack)) return null;
    const sameId = canonicalPackageName(pack.name) === canonicalPackageName(replacementData.pack.name);
    if (!(sameId && pack.manifest_hash) && !approvedReplacements.includes(pack)) return null;
    const source = {...replacementNode, data: replacementData};
    const candidate = replaceAlgorithm(source, pack, connectionInferred);
    if (candidate === source) return null;
    const disconnects = sameId ? replacementDisconnects(candidate, connectionContext, viewIds) : [];
    return {candidate, disconnects};
  };

  const duplicateNodeAtOffset = useCallback((source: Node<Record<string, unknown>>) => {
    setFitInitialGraph(false);
    const copied = duplicateNode(source, newId());
    const inputs = duplicateInputs(source.id, copied.id, edges, connectionContext, viewIds, newId);
    // Commit the node and its inputs in the same event so autosave sees one draft edit.
    setNodes(current => current.map(node => node.selected ? { ...node, selected: false } : node).concat(copied));
    if (inputs.length) setEdges(current => current.concat(inputs));
  }, [edges, connectionContext, viewIds, setNodes, setEdges]);

  const onNodeContextMenu = useCallback((event: React.MouseEvent, node: Node) => {
    event.preventDefault();
    event.stopPropagation();
    setNodes(current => current.map(item => item.id === node.id ? { ...item, selected: true } : item.selected ? { ...item, selected: false } : item));
    setNodeMenu({ nodeId: node.id, position: { x: event.clientX, y: event.clientY } });
  }, [setNodes]);

  const refreshNodeVisualizations = useCallback(async (graphNodeId: string) => {
    // Include handles from the current resolved preview map and the selected
    // generation. The latter matters while a running job has announced an
    // output before normal hydration has populated the map.
    const displayed = previewsByGraphNode[graphNodeId] ?? {};
    const handles = new Map(Object.entries(displayed).map(([port, target]) =>
      [port, { id: target.handle_id, snapshot: target.snapshot_id ?? null }]));
    const currentJob = canvasJobs.find(job => job.graph_node_id === graphNodeId && !job.parent_job_id);
    for (const [port, id] of Object.entries(currentJob?.output_handles ?? {})) {
      handles.set(port, { id, snapshot: currentJob?.snapshot_id ?? null });
    }
    const refreshed = await Promise.all([...handles].map(async ([port, source]) => ({
      port,
      snapshot: source.snapshot,
      info: await getHandle(source.id, true),
    })));
    setPreviewsByGraphNode(previous => {
      const ports = { ...(previous[graphNodeId] ?? {}) };
      for (const { port, snapshot, info } of refreshed) {
        // A running job can publish a newer output while the refresh is fetching metadata.
        if (ports[port] && ports[port].handle_id !== displayed[port]?.handle_id && ports[port].handle_id !== info.handle_id) continue;
        ports[port] = {
          snapshot_id: snapshot,
          port_name: port,
          handle_id: info.handle_id,
          node_id: info.node_id,
          proxy_url: info.proxy_url,
          storage: info.storage as "dir" | "file",
          absolute_path: info.absolute_path,
          deleted: info.deleted_ts !== null,
          tags: info.tags,
          preview: info.preview ?? null,
          dim_labels: info.dim_labels ?? null,
          dim_sizes: info.dim_sizes ?? null,
        };
      }
      return { ...previous, [graphNodeId]: ports };
    });
    // NodeViewerFrame reacts to this by immediately fetching index.json and
    // doing one extra live_globs scan; its regular one-second poll remains.
    const refresh = ++previewRefreshSequence.current;
    setPreviewRefreshByGraphNode(previous => ({ ...previous, [graphNodeId]: refresh }));
  }, [canvasJobs, previewsByGraphNode]);

  // --- selection → NodeInspector ---------------------------------------
  const selectedNode = useMemo(() => nodes.find((n) => n.selected) || null, [nodes]);
  const selectedEdge = useMemo(() => edges.find((e) => e.selected) || null, [edges]);

  // --- edge type labels ------------------------------------------------
  //
  // Re-project the draft graph into ``{GraphNode[], GraphEdge[]}`` shape
  // for ``effectiveOutputType`` to walk (it needs ``tags_from`` back-refs
  // via edges). We do it once per (nodes, edges, catalog) change and
  // patch the label onto each edge's data. Object identity of the edge
  // is preserved when the label didn't change so xyflow doesn't churn.
  const displayEdges = useMemo(() => {
    if (edges.length === 0) return edges;
    const graphNodes = nodes.flatMap((n) => {
      const data = algorithmDataForNode(n);
      if (!data) return [];
      const d = data as AlgorithmNodeData & {
        params?: Record<string, unknown>;
        arrayed_toggle?: boolean;
      };
      return {
        id: n.id,
        ...assemblyFields(d.assembly),
        ...constantFields(d.pack.name),
        ...ifFields(d.pack.name),
        ...portalFields(d.pack.name),
        algorithm_name: data.pack.name,
        algorithm_version: data.pack.version,
        position: n.position,
        // Real params — effectiveOutputType reads dim_labels_from here
        // (e.g. regroup.out → output_dims) so the chip renders the
        // right labels before any handle summary lands.
        params: omitEmptyOptionalPaths(d.pack.params, d.params ?? {}), port_values: (d as AlgorithmNodeData).port_values ?? {},
        assigned_node_id: data.assigned_node_id,
        arrayed_toggle: Boolean(d.arrayed_toggle),
        conditional: d.conditionalDecision ?? undefined,
      };
    });
    const graphEdges = edges.filter((e) => graphNodes.some((n) => n.id === e.source) && graphNodes.some((n) => n.id === e.target)).map((e) => ({
      id: e.id,
      source: e.source,
      sourceHandle: e.sourceHandle ?? "",
      target: e.target,
      targetHandle: e.targetHandle ?? "",
    }));
    // Per-graph-node source job for handleId lookup on NON-previewable
    // ports. ``previewsByGraphNode`` only fills for ports the pack
    // declared as previewable (they get resolved through /api/handles),
    // so generic-utility outputs like ``get-index.item`` (preview:null)
    // have no entry there and the chip would render ``[?]`` even when
    // the backend has real ``dim_sizes`` seeded on the summary cache.
    // Falling back to ``canvasJobs[].output_handles`` covers
    // every port the last run emitted, matching the ``latest_run``
    // payload shape the backend inlines on the graph GET.
    const outputHandleByGraphNode = new Map<string, Record<string, string>>();
    for (const j of canvasJobs) {
      if (!j.graph_node_id) continue;
      if (outputHandleByGraphNode.has(j.graph_node_id)) continue;
      if (j.output_handles) outputHandleByGraphNode.set(j.graph_node_id, j.output_handles);
    }
    return edges.map((e) => {
      const t = effectiveOutputType(e.source, e.sourceHandle ?? "", {
        nodes: graphNodes,
        edges: graphEdges,
        catalogByKey,
      });
      // Show the edge issue reported by execution analysis.
      const invalidReason = edgeIssues.find(issue => issue.kind === 'invalid_edge' && issue.edge_id === e.id)?.message;
      const label = formatTypeLabel(t);
      const labelLong = formatTypeLabelLong(t);
      const sourceHandleName = e.sourceHandle ?? "";
      const resolvedSrc = resolveThroughPortals(graphNodes, graphEdges, e.source, sourceHandleName);
      const effSrc = resolvedSrc?.nodeId ?? e.source;
      const effPort = resolvedSrc?.port ?? sourceHandleName;
      const handleId =
        previewsByGraphNode[effSrc]?.[effPort]?.handle_id
        ?? outputHandleByGraphNode.get(effSrc)?.[effPort]
        ?? null;
      const prev = e.data as TypedEdgeData | undefined;
      const inactiveEdgeSet = effectiveConditionalRouting ? new Set(effectiveConditionalRouting.inactive_edges) : null;
      const branchInactive = inactiveEdgeSet ? inactiveEdgeSet.has(e.id) : false;
      const targetDecision = effectiveConditionalRouting?.decisions[e.target];
      const branchSelected = Boolean(
        !branchInactive &&
        targetDecision?.status === "resolved" &&
        targetDecision.selected_port === (e.targetHandle ?? ""),
      );
      if (
        prev?.invalidReason === invalidReason &&
        prev?.label === label &&
        prev.labelLong === labelLong &&
        prev.handleId === handleId &&
        prev.edgeType === t &&
        Boolean(prev.branchInactive) === branchInactive &&
        Boolean(prev.branchSelected) === branchSelected
      ) {
        return e;
      }
      return {
        ...e,
        data: {
          ...(prev ?? {}),
          label,
          labelLong,
          invalidReason,
          edgeType: t,
          handleId,
          branchInactive,
          branchSelected,
        },
      };
    });
  }, [edges, nodes, catalogByKey, previewsByGraphNode, canvasJobs, edgeIssues, effectiveConditionalRouting]);

  // Snapshot-mode counterparts. Derived from viewingSnapshot +
  // snapshotSelectedGraphNodeId so the read-only inspector reflects
  // whatever node the user has clicked on the frozen canvas.
  const snapshotSelectedJob = useMemo(() => {
    if (!viewingSnapshot || !snapshotSelectedGraphNodeId) return null;
    return (
      viewingSnapshot.jobs.find(
        (j) => j.graph_node_id === snapshotSelectedGraphNodeId,
      ) ?? null
    );
  }, [viewingSnapshot, snapshotSelectedGraphNodeId]);

  const snapshotSelectedPack = useMemo(() => {
    if (!viewingSnapshot || !snapshotSelectedGraphNodeId) return null;
    const gn = viewingSnapshot.graph.nodes.find(
      (n) => n.id === snapshotSelectedGraphNodeId,
    );
    if (!gn || isNonExecutingGraphNode(gn)) return null;
    if (isIfGraphNode(gn)) return ifPresentation();
    if (isPortalInGraphNode(gn)) return portalInPresentation();
    if (isPortalOutGraphNode(gn)) return portalOutPresentation();
    return catalogByKey.get(`${gn.algorithm_name}@${gn.algorithm_version}`) ?? null;
  }, [viewingSnapshot, snapshotSelectedGraphNodeId, catalogByKey]);

  // Compose props for the EdgeInspector. Draft vs snapshot: both funnel
  // into the same component with the same shape; the difference is only
  // *where* the source handle id comes from (draft: previewsByGraphNode
  // lookup; snapshot: SnapshotJob.output_handles). Returns null when
  // nothing is selected or when the selected edge can't be resolved
  // (source node disappeared etc.).
  const edgeInspectorProps = useMemo(() => {
    if (viewingSnapshot) {
      if (!snapshotSelectedEdgeId) return null;
      const ge = viewingSnapshot.graph.edges.find(
        (e) => e.id === snapshotSelectedEdgeId,
      );
      if (!ge) return null;
      const srcNode = viewingSnapshot.graph.nodes.find((n) => n.id === ge.source);
      const tgtNode = viewingSnapshot.graph.nodes.find((n) => n.id === ge.target);
      if (!srcNode || !tgtNode || isNonExecutingGraphNode(srcNode) || isNonExecutingGraphNode(tgtNode)) return null;
      const srcPack =
        catalogByKey.get(
          `${srcNode.algorithm_name}@${srcNode.algorithm_version}`,
        ) ?? null;
      const tgtPack =
        catalogByKey.get(
          `${tgtNode.algorithm_name}@${tgtNode.algorithm_version}`,
        ) ?? null;
      const portSpec = srcPack?.outputs[ge.sourceHandle] ?? null;
      const type = effectiveOutputType(ge.source, ge.sourceHandle, {
        nodes: viewingSnapshot.graph.nodes,
        edges: viewingSnapshot.graph.edges,
        catalogByKey,
      });
      // Source handle from the frozen job for this graph node (if any
      // job attributed to this slot produced named outputs).
      const resolvedSnapSrc = resolveThroughPortals(
        viewingSnapshot.graph.nodes,
        viewingSnapshot.graph.edges,
        ge.source,
        ge.sourceHandle,
      );
      const effSnapNodeId = resolvedSnapSrc?.nodeId ?? ge.source;
      const effSnapPort = resolvedSnapSrc?.port ?? ge.sourceHandle;
      const srcJob = viewingSnapshot.jobs.find(
        (j) => j.graph_node_id === effSnapNodeId,
      );
      const handleId = srcJob?.output_handles?.[effSnapPort] ?? null;
      // We don't know the producing compute node without a getHandle
      // round-trip; the inspector fetches HandleInfo internally which
      // carries node_id — but the OpenInCocoderButton needs the full
      // ComputeNode object. Pass null here; the button will render but
      // show the "not configured" guide until the user connects it.
      // (A follow-up can resolve node_id → ComputeNode after the
      // handle loads.)
      const computeNode = null;
      return {
        edgeId: ge.id,
        edgeType: type,
        source: {
          node: srcNode,
          pack: srcPack,
          portName: ge.sourceHandle,
          portSpec,
          handleId,
          computeNode,
        },
        target: {
          node: tgtNode,
          pack: tgtPack,
          portName: ge.targetHandle,
        },
      };
    }
    // Draft view.
    if (!selectedEdge) return null;
    const srcRf = nodes.find((n) => n.id === selectedEdge.source);
    const tgtRf = nodes.find((n) => n.id === selectedEdge.target);
    if (!srcRf || !tgtRf) return null;
    const srcData = algorithmDataForNode(srcRf);
    const tgtData = algorithmDataForNode(tgtRf);
    // A view has no pack and its input edge is only an observation. It has
    // no algorithm-port inspector to render.
    if (!srcData || !tgtData) return null;
    const srcPack = srcData.pack;
    const tgtPack = tgtData.pack;
    const sourceHandle = selectedEdge.sourceHandle ?? "";
    const targetHandle = selectedEdge.targetHandle ?? "";
    const portSpec = srcPack.outputs[sourceHandle] ?? null;
    // Rebuild GraphNode/Edge shape for effectiveOutputType (matches
    // displayEdges above; kept inline because the args differ enough
    // that pulling into a helper wouldn't pay for itself).
    const graphNodes = nodes.flatMap((n) => {
      const data = algorithmDataForNode(n);
      if (!data) return [];
      const d = data as AlgorithmNodeData & {
        params?: Record<string, unknown>;
        arrayed_toggle?: boolean;
      };
      return {
        id: n.id,
        ...assemblyFields(d.assembly),
        ...constantFields(d.pack.name),
        ...ifFields(d.pack.name),
        ...portalFields(d.pack.name),
        algorithm_name: data.pack.name,
        algorithm_version: data.pack.version,
        position: n.position,
        params: omitEmptyOptionalPaths(d.pack.params, d.params ?? {}), port_values: (d as AlgorithmNodeData).port_values ?? {},
        assigned_node_id: data.assigned_node_id,
        arrayed_toggle: Boolean(d.arrayed_toggle),
      };
    });
    const graphEdges = edges.map((e) => ({
      id: e.id,
      source: e.source,
      sourceHandle: e.sourceHandle ?? "",
      target: e.target,
      targetHandle: e.targetHandle ?? "",
    }));
    const type = effectiveOutputType(selectedEdge.source, sourceHandle, {
      nodes: graphNodes,
      edges: graphEdges,
      catalogByKey,
    });
    const resolvedDraftSrc = resolveThroughPortals(graphNodes, graphEdges, selectedEdge.source, sourceHandle);
    const effDraftNodeId = resolvedDraftSrc?.nodeId ?? selectedEdge.source;
    const effDraftPort = resolvedDraftSrc?.port ?? sourceHandle;
    const target = previewsByGraphNode[effDraftNodeId]?.[effDraftPort];
    const computeNode =
      target && target.node_id ? computeNodesById[target.node_id] ?? null : null;
    // Build a synthetic GraphNode from the react-flow node so the
    // EdgeInspector doesn't have to know the difference.
    const srcNode: GraphNodeModel = {
      id: srcRf.id,
      algorithm_name: srcPack.name,
      algorithm_version: srcPack.version,
      position: srcRf.position,
      params: {},
      assigned_node_id: srcData.assigned_node_id,
      arrayed_toggle: Boolean(
        (srcData as AlgorithmNodeData & { arrayed_toggle?: boolean })
          .arrayed_toggle,
      ),
    };
    const tgtNode: GraphNodeModel = {
      id: tgtRf.id,
      algorithm_name: tgtPack.name,
      algorithm_version: tgtPack.version,
      position: tgtRf.position,
      params: {},
      assigned_node_id: tgtData.assigned_node_id,
      arrayed_toggle: Boolean(
        (tgtData as AlgorithmNodeData & { arrayed_toggle?: boolean })
          .arrayed_toggle,
      ),
    };
    return {
      edgeId: selectedEdge.id,
      edgeType: type,
      source: {
        node: srcNode,
        pack: srcPack,
        portName: sourceHandle,
        portSpec,
        handleId: target?.handle_id ?? null,
        computeNode,
      },
      target: {
        node: tgtNode,
        pack: tgtPack,
        portName: targetHandle,
      },
    };
  }, [
    viewingSnapshot,
    snapshotSelectedEdgeId,
    selectedEdge,
    nodes,
    edges,
    catalogByKey,
    previewsByGraphNode,
    computeNodesById,
  ]);

  const onInspectorChange = useCallback(
    (patch: Partial<GraphNodeModel>) => {
      if (!selectedNode) return;
      setNodes((ns) =>
        ns.map((n) => {
          if (n.id !== selectedNode.id) return n;
          if (commentNodeData(n.data)) {
            return {
              ...n,
              data: {
                ...n.data,
                ...(patch.comment !== undefined ? { comment: patch.comment } : {}),
              },
            };
          }
          if ((n.data as ViewNodeData).kind === "view") {
            return {
              ...n,
              data: {
                ...n.data,
                ...(patch.title !== undefined ? { title: patch.title } : {}),
                ...(patch.comment !== undefined ? { comment: patch.comment } : {}),
              },
            };
          }
          return {
            ...n,
            data: {
              ...n.data,
              ...(patch.device !== undefined ? {device: patch.device} : {}),
              assigned_node_id:
                patch.device !== undefined ? null : patch.assigned_node_id !== undefined
                  ? patch.assigned_node_id
                  : n.data.assigned_node_id,
              ...(patch.param_bindings ? {param_bindings: patch.param_bindings} : {}),
              ...(patch.port_values ? {port_values: patch.port_values} : {}),
              ...(patch.params ? { params: mergeParameterPatch((n.data as AlgorithmNodeData).pack, (n.data as AlgorithmNodeData).params ?? {}, patch.params) } : {}),
              ...(patch.arrayed_toggle !== undefined
                ? { arrayed_toggle: patch.arrayed_toggle }
                : {}),
              ...(patch.parallelism !== undefined
                ? { parallelism: patch.parallelism }
                : {}),
              ...(patch.comment !== undefined
                ? { comment: patch.comment }
                : {}),
            },
          };
        }),
      );
    },
    [selectedNode, setNodes],
  );

  // --- click a Jobs row → select the corresponding canvas node --------
  const onSelectGraphNode = useCallback(
    (graphNodeId: string) => {
      setNodes((ns) =>
        ns.map((n) => ({ ...n, selected: n.id === graphNodeId })),
      );
    },
    [setNodes],
  );

  // --- graph <-> wire ---------------------------------------------------
  const toGraph = useCallback((): WorkflowGraph => {
    return {
      variables,
      recipe_dependencies: lastHydratedWireRef.current?.recipe_dependencies ?? [],
      execution: lastHydratedWireRef.current?.execution ?? null,
      pinned_params: pinnedParams,
      case_preview_nodes: casePreviewNodes,
      nodes: nodes.map((n) => {
        if (commentNodeData(n.data)) {
          return {
            id: n.id,
            kind: "comment" as const,
            comment: normalizeNodeComment(n.data.comment),
            position: { x: n.position.x, y: n.position.y },
          };
        }
        if ((n.data as ViewNodeData).kind === "view") {
          const d = n.data as ViewNodeData;
          return {
            id: n.id,
            kind: "view" as const,
            view_type: "artifact-preview" as const,
            title: d.title ?? "视图",
            comment: normalizeNodeComment(d.comment),
            position: { x: n.position.x, y: n.position.y },
          };
        }
        const d = n.data as AlgorithmNodeData & {
          params?: Record<string, unknown>;
          arrayed_toggle?: boolean;
          parallelism?: number;
        };
        const isBuiltinIf = isIfName(d.pack.name);
        const isBuiltinPortal = isPortalName(d.pack.name);
        const isBuiltinNonDevice = isBuiltinIf || isBuiltinPortal;
        return {
          id: n.id,
          ...assemblyFields(d.assembly), ...constantFields(d.pack.name), ...ifFields(d.pack.name), ...portalFields(d.pack.name),
          algorithm_name: d.pack.name,
          algorithm_version: d.pack.version,
          ...(!isBuiltinNonDevice && d.interface_snapshot ? {interface_snapshot:d.interface_snapshot} : {}),
          ...(d.code_identity === null ? {code_identity:null} : {}),
          position: { x: n.position.x, y: n.position.y },
          local_params: isBuiltinPortal ? [] : (d.local_params ?? []),
          param_bindings: isBuiltinPortal ? {} : (d.param_bindings ?? {}),
          params: isPortalInName(d.pack.name) ? {} : omitEmptyOptionalPaths(d.pack.params, d.params ?? {}),
          port_values: isBuiltinPortal ? {} : (d.pack.manifest_hash ? reconcileInlineValues(d.pack.inputs, d.port_values, edges.filter(e => e.target === n.id).map(e => e.targetHandle), !!(d.arrayed_toggle && d.pack.arrayable)) : d.port_values),
          ...(isBuiltinNonDevice ? {} : { device: d.device ?? "default" }),
          assigned_node_id: isBuiltinNonDevice ? null : d.assigned_node_id,
          // Structural — see docs/pack-spec.md#arrayed-and-arrayable.
          arrayed_toggle: isBuiltinPortal ? false : Boolean(d.arrayed_toggle),
          // Structural — bounded parallel shard dispatch (default 1).
          parallelism: Math.max(1, Number(d.parallelism ?? 1)),
          // Cosmetic — persisted with the workflow so it survives
          // refresh + cross-device browsing (the whole point of the
          // "not localStorage" decision).
          preview_open: previewOpenByGraphNode[n.id] ?? null,
          comment: normalizeNodeComment(d.comment),
        };
      }),
      edges: edges.map(serializeDraftEdge),
    } as unknown as WorkflowGraph;
  }, [nodes, edges, previewOpenByGraphNode, pinnedParams, variables, casePreviewNodes]);

  const fromGraph = useCallback(
    (graph: WorkflowGraph): void => {
      setVariables(graph.variables ?? {});
      setPinnedParams(graph.pinned_params ?? {});
      setCasePreviewNodes(graph.case_preview_nodes ?? {});
      // Seed the observer-state map from the graph's own cosmetic
      // fields — this replaces the pre-existing localStorage seed.
      // Any graph node with a stored preview_open opens its drawer on
      // hydration; stale port names are guarded at render time by
      // ``AlgorithmNode`` (``previews?.[previewOpen]``), so a handle
      // that has since been GC'd degrades to a closed drawer.
      setPreviewOpenByGraphNode(() => {
        const next: Record<string, string | null> = {};
        for (const gn of graph.nodes) {
          if (gn.preview_open) next[gn.id] = gn.preview_open;
        }
        return next;
      });
      // Stash the wire graph for the catalog-change re-hydration effect
      // below. If a subset of packs is missing at first-pass hydration
      // (typical: this tab loaded before a newly-shipped pack landed in
      // the compute node's inventory), the dropped nodes leave their
      // edges dangling in ReactFlow — dropping the visible edge count.
      // Once the WS ``node_online``/``packs_updated`` broadcast fills
      // the catalog, the effect re-runs this hydrator with the same
      // wire graph and the dropped nodes come back.
      lastHydratedWireRef.current = graph;
      // Seed the edge-chip summary cache from the backend's inline
      // ``latest_run.output_handles`` payload. Without this every
      // mounted TypedEdge would fire a ``getHandleSummary`` round-trip
      // before its chip could render ``image[cam:21]``; with the seed
      // the chip paints synchronously on first render. Live handles
      // that pop in later (a fresh run's ``output_handles`` frame)
      // still go through the lazy fetch path — this seed only covers
      // the cold-load initial paint.
      for (const gn of graph.nodes) {
        const outputs = gn.latest_run?.output_handles;
        if (!outputs) continue;
        for (const oh of Object.values(outputs)) {
          seedEdgeSummaryFacts(oh.handle_id, oh);
        }
      }
      const missingPacks: string[] = [];
      const hydratedNodes = graph.nodes
        .map((gn) => {
          if (isCommentGraphNode(gn)) {
            return {
              id: gn.id,
              type: "comment",
              position: gn.position,
              data: { kind: "comment", comment: gn.comment ?? null } as CommentNodeData,
            } as Node<any>;
          }
          if (isViewGraphNode(gn)) {
            return {
              id: gn.id,
              type: "view",
              position: gn.position,
              dragHandle: ".hl-view-drag-handle",
              data: { kind: "view", title: gn.title ?? "视图", comment: gn.comment ?? null },
            } as Node<any>;
          }
          const isBuiltinIf = isIfGraphNode(gn);
          const isBuiltinPortalIn = isPortalInGraphNode(gn);
          const isBuiltinPortalOut = isPortalOutGraphNode(gn);
          const isBuiltinNoReplacement = isBuiltinIf || isBuiltinPortalIn || isBuiltinPortalOut;
          const found = isBuiltinIf
            ? ifPresentation()
            : isBuiltinPortalIn
              ? portalInPresentation()
              : isBuiltinPortalOut
                ? portalOutPresentation()
                : latestCatalogByKey.current.get(`${gn.algorithm_name}@${gn.algorithm_version}`);
          const pack: CatalogPack = found ?? {
            name: gn.algorithm_name, version: gn.algorithm_version,
            manifest_hash: "", node_ids: [], description: "包未发现（未安装/未发现）",
            category: [], docs: null, source_entry: null, params: {},
            inputs: Object.fromEntries(graph.edges.filter(e => e.target === gn.id).map(e => [e.targetHandle, {tags: [], storage: "file", required: true, description: null}])),
            outputs: Object.fromEntries(graph.edges.filter(e => e.source === gn.id).map(e => [e.sourceHandle, {tags: [], storage: "file", preview: null, description: null}])),
          };
          if (!found) missingPacks.push(`${gn.algorithm_name}@${gn.algorithm_version}`);
          const ownReplacementBaseline = isBuiltinNoReplacement ? null : replacementBaselineFromGraph(pack, gn.port_types, gn.arrayed_toggle, found?.arrayable);
          // Exact installed versions carry a complete immutable I/O contract.
          // This also covers legacy graph nodes that did not persist
          // ``port_types`` and are currently in fan-out mode.
          const catalogReplacementBaseline = !isBuiltinNoReplacement && found?.manifest_hash ? found : null;
          const connectionInferred = !isBuiltinNoReplacement && !ownReplacementBaseline && !catalogReplacementBaseline
            && replacementCandidatesFromConnections(gn.id, graph, catalog).length > 0;
          const node: Node<AlgorithmNodeData> = {
            id: gn.id,
            type: "algorithm",
            position: gn.position,
            data: {
              pack,
              interface_snapshot: isBuiltinIf ? undefined : gn.interface_snapshot,
              replacementBaseline: isBuiltinIf ? undefined : (catalogReplacementBaseline ?? ownReplacementBaseline ?? (connectionInferred ? pack : undefined)),
              replacementBasis: isBuiltinIf ? undefined : (ownReplacementBaseline ? undefined : catalogReplacementBaseline ? `依据本机 ${found!.name}@${found!.version} 的完整 I/O 声明` : connectionInferred ? '基于图上已使用的连线/内联输入推断（弱保证：未使用端口未验证）' : undefined),
              replacementMode: isBuiltinIf ? undefined : (ownReplacementBaseline || catalogReplacementBaseline ? 'strict' : connectionInferred ? 'connections' : undefined),
              assembly: gn.assembly,
              device: isBuiltinIf ? undefined : (gn.device ?? "default"),
              assigned_node_id: isBuiltinIf ? null : gn.assigned_node_id,
              ...({ local_params: gn.local_params, param_bindings: gn.param_bindings, params: omitEmptyOptionalPaths(pack.params, gn.params ?? {}), port_values: found ? reconcileInlineValues(pack.inputs, gn.port_values, graph.edges.filter(e => e.target === gn.id).map(e => e.targetHandle), !!(gn.arrayed_toggle && pack.arrayable)) : gn.port_values } as object),
              ...({ arrayed_toggle: gn.arrayed_toggle ?? false } as object),
              ...({ parallelism: gn.parallelism ?? 1 } as object),
              runtime: runtimeByGraphNode[gn.id],
              previews: previewsByGraphNode[gn.id],
              nodeViewerFrames: nodeViewerFramesByGraphNode[gn.id],
              previewOpen: previewOpenByGraphNode[gn.id] ?? null,
              comment: gn.comment ?? null,
            },
          };
          return node;
        })
        .filter(Boolean) as Node<AlgorithmNodeData>[];
      if (missingPacks.length > 0) {
        console.warn(
          `fromGraph: preserved ${missingPacks.length} unresolved node(s) — pack(s) missing from catalog:`,
          missingPacks,
          "(will re-hydrate when catalog fills in)",
        );
      }
      setNodes(hydratedNodes);
      setEdges(graph.edges.map(hydrateDraftEdge));
      // Defensive re-measure kick — see the useEffect below. We
      // record which node ids just got hydrated so the effect knows
      // to call ``updateNodeInternals`` on them once the DOM has
      // been updated. (Calling it synchronously here would find no
      // matching DOM nodes because the setNodes commit hasn't
      // happened yet.)
      pendingRemeasureRef.current = hydratedNodes.map((n) => n.id);
    },
    [
      catalogByKey,
      setNodes,
      setEdges,
      runtimeByGraphNode,
      previewsByGraphNode,
      nodeViewerFramesByGraphNode,
      previewOpenByGraphNode,
    ],
  );

  // Resolve placeholders in place: preserve edits made while dependencies were absent.
  useEffect(() => {
    setNodes(previous => previous.map(node => {
      if (node.type !== "algorithm") return node;
      const data = node.data as AlgorithmNodeData;
      if (data.pack.manifest_hash) return node;
      const pack = catalogByKey.get(`${data.pack.name}@${data.pack.version}`);
      return pack ? {...node, data: {...data, pack}} : node;
    }));
  }, [catalogByKey, setNodes]);

  // Force xyflow to re-parse handle positions after every hydration.
  //
  // Failure mode this closes off: xyflow's ``adoptUserNodes`` resets
  // ``handleBounds`` to ``undefined`` whenever the userNode identity
  // changes and the userNode has no ``measured`` field yet. During
  // cold-load the sequence is:
  //   1. ``fromGraph`` sets 11 fresh nodes (no measured).
  //   2. The runtime-sync ``useEffect`` fires with drawer-open state
  //      and creates new object identities for the ``preview_open``
  //      nodes (src, fx in the classic STG shape).
  //   3. Both adoptions run before the browser's initial
  //      ResizeObserver tick.
  //   4. RO's tick fires, sets handleBounds on the internal nodes,
  //      applyNodeChanges backfills ``measured`` on the React user
  //      nodes.
  //   5. If step 3 raced ahead of step 4, ``handleBounds`` ends up
  //      undefined on the 9 nodes whose dimensions never changed
  //      (drawer-closed → same 220×N as before → RO doesn't refire),
  //      and edges attached to their handles silently drop out via
  //      ``getEdgePosition``.
  //
  // Reproduction: ~1/30 cold-loads on a 4× CPU-throttled headless
  // Chromium — matches the "经常" (often) intermittency the user
  // reported on the ``classic STG (arrayed)`` workflow (14 edges → 1).
  //
  // The fix: after each fromGraph, explicitly force xyflow to
  // re-parse handles from the DOM. ``useUpdateNodeInternals`` schedules
  // an rAF that queries each node's DOM element and calls the store's
  // ``updateNodeInternals`` — idempotent when handleBounds is already
  // correct, restorative when it's ``undefined``. ``pendingRemeasureRef``
  // itself is declared earlier so the catalog-refresh effect can seed it
  // too when a real pack edit forces identity churn.
  useEffect(() => {
    const ids = pendingRemeasureRef.current;
    if (ids.length === 0) return;
    pendingRemeasureRef.current = [];
    updateNodeInternals(ids);
  }, [nodes, updateNodeInternals]);

  // --- toolbar handlers -------------------------------------------------
  // --- autosave ---------------------------------------------------------
  //
  // Canonical serialised form the autosave hook watches. Includes
  // workflow_name + the full graph (nodes with params + position, plus
  // edges). Position IS included so drag-drops persist, but note we do
  // NOT trigger cosmetic PATCH from here — the cosmetic PATCH path is
  // still available for callers that want to mirror the change to the
  // workflow's latest snapshot (draft view hydration only reads from
  // the snapshot for state badges + previews, not for position).
  //
  // The empty-string sentinel gates the initial mount before the
  // catalog has loaded and the graph has been hydrated; the hook skips
  // saving when it sees "".
  const autosaveSnapshot = useMemo(() => {
    if (viewingSnapshot) return "";
    return JSON.stringify({ name: workflowName, graph: toGraph() });
  }, [catalog.length, viewingSnapshot, workflowName, toGraph]);

  // Structural diff between in-memory draft and the latest snapshot. Empty
  // when no snapshot exists yet or when the draft matches (structural only —
  // position / preview_open excluded). Passed to RunsPanel to drive both the
  // sentinel row visibility and the "检查" modal content.
  const analysisGraph = useMemo(
    () => ({ ...toGraph(), variable_values: visibleCaseValues }),
    [toGraph, visibleCaseValues, lastHydratedWireRef.current],
  );
  const capabilityChecks = useCapabilityChecks(analysisGraph, JSON.stringify([catalog.map(p => [p.name, p.version, p.manifest_hash]), computeNodes.map(n => n.node_id), reconnectTick, workflowDevices.state?.revision]), !viewingSnapshot, workflowId);
  const analysisCaseId = cases.caseScoped ? (cases.selected || null) : null;
  const awaitingCaseId = cases.caseScoped && !cases.selected && !cases.error;
  const executionAnalysis = useExecutionAnalysis(
    awaitingCaseId ? null : workflowId,
    analysisGraph,
    {
      caseId: analysisCaseId,
      snapshotId: cases.caseScoped ? (cases.snapshot?.snapshot_id ?? null) : latestSnapshotId,
      snapshotGraph: cases.caseScoped ? (cases.snapshot?.graph ?? null) : latestSnapshotGraph,
      jobs: cases.caseScoped ? cases.canvasJobs : latestSnapshotJobs,
      catalog,
      devices: computeNodes,
      reconnect: reconnectTick + snapshotRefreshTick + (workflowDevices.state?.revision ?? 0),
    },
  );
  useEffect(() => {
    if (executionAnalysis.data) {
      setEdgeIssues(executionAnalysis.data.issues ?? []);
      setConditionalRouting(executionAnalysis.data.routing ?? null);
    }
  }, [executionAnalysis.data]);
  const analysisEditMatches = executionAnalysis.isCurrent || (
    Boolean(executionAnalysis.data) && executionAnalysis.edit === executionAnalysis.resultEdit
  );
  const analysisGraphNodes = analysisEditMatches ? executionAnalysis.data?.graph.nodes : undefined;
  const resolvedCanvasContext = useMemo(() => ({
    ...canvasContextValue,
    onRenamePortalIn: viewingSnapshot ? undefined : renamePortalIn,
    onCreatePortalOutput: viewingSnapshot ? undefined : createPortalOutput,
    onFocusNode: viewingSnapshot ? undefined : focusCanvasNode,
    casePreviewNodes,
    effectiveParamsByNode: Object.fromEntries(
      (viewingSnapshot?.graph.nodes ?? analysisGraphNodes ?? []).map(node => {
        if (viewingSnapshot) return [node.id, node.params];
        const params = { ...node.params };
        for (const [parameter, variable] of Object.entries(node.param_bindings ?? {})) {
          params[parameter] = Object.hasOwn(visibleCaseValues, variable) ? visibleCaseValues[variable] : variables[variable]?.default;
        }
        return [node.id, params];
      }),
    ),
  }), [canvasContextValue, viewingSnapshot, renamePortalIn, createPortalOutput, focusCanvasNode, casePreviewNodes, analysisGraphNodes, visibleCaseValues, variables]);
  const draftDiff: DiffItem[] = executionAnalysis?.data?.diff ?? [];
  useEffect(() => {
    // Keep the last validated selection while the periodic refresh is in
    // flight; a transient clear made completed nodes look never-run.
    if (executionAnalysis.isCurrent) {
      const analysed = executionAnalysis.data?.canvas_jobs ?? [];
      setCanvasJobs((current) =>
        retainLiveCanvasJobs(analysed, current, latestSnapshotIdRef.current),
      );
      setAwaitingInitialEvidence(false);
    }
  }, [executionAnalysis.data, executionAnalysis.isCurrent]);

  useEffect(() => {
    if (executionAnalysis.status === "error") {
      setAwaitingInitialEvidence(false);
      setHydrating(false);
    }
  }, [executionAnalysis.status]);

  // State and previews use the same validated parent generation, with no run window.
  useEffect(() => {
    let cancelled = false;
    // A new top-level job is a new output generation for that node. Clear
    // only that node's prior artifacts; resetting every preview map here made
    // every completed fan-out shard blank the entire canvas for one render.
    const generationByNode: Record<string, string> = {};
    for (const job of canvasJobs) if (job.graph_node_id && !job.parent_job_id) generationByNode[job.graph_node_id] = job.job_id;
    const changedGenerations = new Set<string>();
    for (const [nodeId, generation] of Object.entries(generationByNode)) {
      if (previewGenerationByNodeRef.current[nodeId] && previewGenerationByNodeRef.current[nodeId] !== generation) changedGenerations.add(nodeId);
    }
    for (const nodeId of Object.keys(previewGenerationByNodeRef.current)) {
      if (!generationByNode[nodeId]) changedGenerations.add(nodeId);
    }
    previewGenerationByNodeRef.current = generationByNode;
    if (changedGenerations.size > 0) {
      for (const key of Object.keys(previewSettledByKeyRef.current)) {
        const nodeId = key.split("\u0000", 1)[0];
        if (changedGenerations.has(nodeId)) {
          delete previewSettledByKeyRef.current[key];
        }
      }
    }
    const dropChangedNodes = <T,>(previous: Record<string, T>): Record<string, T> => {
      if (changedGenerations.size === 0) return previous;
      let changed = false;
      const next = { ...previous };
      for (const nodeId of changedGenerations) if (nodeId in next) { delete next[nodeId]; changed = true; }
      return changed ? next : previous;
    };
    setPreviewsByGraphNode(dropChangedNodes);
    setPreviewShardsByGraphNode(dropChangedNodes);
    setPreviewLoadingByGraphNode(dropChangedNodes);
    setPreviewFactsPendingByGraphNode(dropChangedNodes);
    setPreviewFactsFailedByGraphNode(dropChangedNodes);
    setPreviewFactsByGraphNode(dropChangedNodes);
    setPreviewLoadErrorsByGraphNode(dropChangedNodes);
    void (async () => {
      try {
        const perGraphPreviewWork: Array<{
          snapshotId: string;
          graphNodeId: string;
          portName: string;
          handleId: string;
        }> = [];
        const perShardPreviewWork: Array<{
          snapshotId: string;
          graphNodeId: string;
          portName: string;
          handleId: string;
          elementId: string;
        }> = [];
        const filledGnids = new Set<string>();
        for (const job of canvasJobs) {
          const gnid = job.graph_node_id;
          if (!gnid) continue;
          const shardEl = job.shard_element_id ?? null;
          const isShard = job.parent_job_id != null && shardEl != null;
          if (isShard) {
            for (const [portName, handleId] of Object.entries(
              job.output_handles ?? {},
            )) {
              perShardPreviewWork.push({
                snapshotId: job.snapshot_id,
                graphNodeId: gnid,
                portName,
                handleId,
                elementId: shardEl,
              });
            }
            continue;
          }
          if (filledGnids.has(gnid)) continue;
          filledGnids.add(gnid);
          for (const [portName, handleId] of Object.entries(
            job.output_handles ?? {},
          )) {
            perGraphPreviewWork.push({
              snapshotId: job.snapshot_id,
              graphNodeId: gnid,
              portName,
              handleId,
            });
          }
        }
        const order = previewNodeOrderRef.current;
        const allPreviewWork = sortPreviewWork(
          [...perGraphPreviewWork, ...perShardPreviewWork],
          order,
        );
        if (allPreviewWork.length === 0) {
          previewWorkByKeyRef.current = {};
          previewSettledByKeyRef.current = {};
          setHydrating(false);
          return;
        }
        setActiveHandlePriorities(
          allPreviewWork.map((item) => [
            item.handleId,
            previewWorkPriority(item, order),
          ]),
        );
        const itemKey = (item: (typeof allPreviewWork)[number]) =>
          `${item.graphNodeId}\u0000${item.portName}\u0000${"elementId" in item ? item.elementId : ""}`;
        const itemIdentity = (item: (typeof allPreviewWork)[number]) =>
          `${item.handleId}\u0000${typeGeneration}`;
        const nextWorkByKey: Record<string, string> = {};
        const newWork: typeof allPreviewWork = [];
        const workToFetch: typeof allPreviewWork = [];
        for (const item of allPreviewWork) {
          const key = itemKey(item);
          const identity = itemIdentity(item);
          nextWorkByKey[key] = identity;
          if (previewWorkByKeyRef.current[key] !== identity) {
            newWork.push(item);
          }
          if (previewSettledByKeyRef.current[key] !== identity) {
            workToFetch.push(item);
          }
        }
        previewWorkByKeyRef.current = nextWorkByKey;
        for (const key of Object.keys(previewSettledByKeyRef.current)) {
          if (nextWorkByKey[key] !== previewSettledByKeyRef.current[key]) {
            delete previewSettledByKeyRef.current[key];
          }
        }
        // Existing handles are already painted. Mark only newly materialised
        // shard/parent handles loading, preserving every other node's data
        // identity and preventing React Flow from re-adopting the whole graph.
        if (newWork.length > 0) setPreviewLoadingByGraphNode(previous => {
          let next = previous;
          for (const item of newWork) {
            if (next[item.graphNodeId]?.[item.portName]) continue;
            if (next === previous) next = { ...previous };
            next[item.graphNodeId] = { ...(next[item.graphNodeId] ?? {}), [item.portName]: true };
          }
          return next;
        });
        // Apply the selected runtime and its port-level loading map together.
        // This prevents the one-render "never ran" flash between them.
        setHydrating(false);
        if (workToFetch.length === 0) {
          return;
        }
        const handleIds = [...new Set(workToFetch.map(item => item.handleId))];
        const fetchedHandleSet = new Set(handleIds);
        const applyFacts = (response: Awaited<ReturnType<typeof getHandleFacts>>) => {
          if (cancelled) return [] as string[];
          const pendingIds = new Set<string>();
          const failedIds = new Map<string, string>();
          const readyByHandle = new Map<string, Record<string, unknown>>();
          for (const fact of response.facts) {
            if (fact.status === "ready" && fact.facts) {
              seedEdgeFacts(fact.handle_id, fact.facts);
              readyByHandle.set(fact.handle_id, fact.facts);
            }
            if (fact.status === "pending") pendingIds.add(fact.handle_id);
            if (fact.status === "failed") failedIds.set(fact.handle_id, fact.error || "产物信息不可用");
          }
          const touchedItems = workToFetch.filter((item) => fetchedHandleSet.has(item.handleId));
          setPreviewFactsPendingByGraphNode((previous) => {
            let next = previous;
            for (const item of touchedItems) {
              const isPending = pendingIds.has(item.handleId);
              const hadPending = Boolean(next[item.graphNodeId]?.[item.portName]);
              if (isPending === hadPending) continue;
              if (next === previous) next = { ...previous };
              const ports = { ...(next[item.graphNodeId] ?? {}) };
              if (isPending) ports[item.portName] = true;
              else delete ports[item.portName];
              next[item.graphNodeId] = ports;
            }
            return next;
          });
          setPreviewFactsFailedByGraphNode((previous) => {
            let next = previous;
            for (const item of touchedItems) {
              const error = failedIds.get(item.handleId);
              const prevErr = next[item.graphNodeId]?.[item.portName];
              if (error === prevErr) continue;
              if (next === previous) next = { ...previous };
              const ports = { ...(next[item.graphNodeId] ?? {}) };
              if (error) ports[item.portName] = error;
              else delete ports[item.portName];
              next[item.graphNodeId] = ports;
            }
            return next;
          });
          // A follow-up poll only contains the handles that were pending on
          // the prior pass.  Merge it so ready facts already painted on other
          // ports do not disappear while one slow artifact is still probing.
          setPreviewFactsByGraphNode((previous) => {
            let next = previous;
            for (const item of touchedItems) {
              const facts = readyByHandle.get(item.handleId);
              if (!facts) continue;
              if (next === previous) next = { ...previous };
              next[item.graphNodeId] = { ...(next[item.graphNodeId] ?? {}), [item.portName]: facts };
            }
            return next;
          });
          return [...pendingIds];
        };

        // Facts are the first and only high-priority handle request. A newly
        // completed job may still be probing its artifact tree; poll the tiny
        // durable record briefly, never inventing a size while it is pending.
        let pendingIds: string[] = [];
        try {
          pendingIds = applyFacts(await getHandleFacts(handleIds));
          void (async () => {
            for (let attempt = 0; pendingIds.length > 0 && attempt < 8 && !cancelled; attempt += 1) {
              await new Promise(resolve => setTimeout(resolve, 500));
              pendingIds = applyFacts(await getHandleFacts(pendingIds));
            }
          })().catch(error => console.warn("batched handle facts refresh failed", error));
        } catch (error) {
          // Facts are enrichment. Full metadata below remains the fallback for
          // previews, and this must not turn an expected probe delay into UI
          // error state.
          console.warn("batched handle facts lookup failed", error);
        }
        await Promise.allSettled(workToFetch.map(async (item) => {
          const key = itemKey(item);
          const identity = itemIdentity(item);
          try {
            const info = await getHandle(
              item.handleId,
              false,
              previewWorkPriority(item, order),
            );
            if (cancelled) return;
            previewSettledByKeyRef.current[key] = identity;
            if ("elementId" in item) {
              setPreviewShardsByGraphNode(prev => {
                const port = [...(prev[item.graphNodeId]?.[item.portName] ?? [])];
                if (!port.some(e => e.element_id === item.elementId)) port.push({ element_id: item.elementId as string, handle_id: info.handle_id, proxy_url: info.proxy_url, storage: info.storage as "dir" | "file" });
                return { ...prev, [item.graphNodeId]: { ...(prev[item.graphNodeId] ?? {}), [item.portName]: port } };
              });
            } else {
              const target: PreviewTarget = { snapshot_id: item.snapshotId, port_name: item.portName, handle_id: info.handle_id, node_id: info.node_id, proxy_url: info.proxy_url, storage: info.storage as "dir" | "file", absolute_path: info.absolute_path, deleted: info.deleted_ts !== null, tags: info.tags, preview: info.preview ?? null, dim_labels: info.dim_labels ?? null, dim_sizes: info.dim_sizes ?? null };
              setPreviewsByGraphNode(prev => ({ ...prev, [item.graphNodeId]: { ...(prev[item.graphNodeId] ?? {}), [item.portName]: target } }));
            }
          } catch (error) {
            if (!cancelled) setPreviewLoadErrorsByGraphNode(prev => ({ ...prev, [item.graphNodeId]: { ...(prev[item.graphNodeId] ?? {}), [item.portName]: error instanceof Error ? error.message : "handle lookup failed" } }));
          } finally {
            if (!cancelled) setPreviewLoadingByGraphNode(prev => {
              if (!prev[item.graphNodeId]?.[item.portName]) return prev;
              return { ...prev, [item.graphNodeId]: { ...(prev[item.graphNodeId] ?? {}), [item.portName]: false } };
            });
          }
        }));
      } finally { /* each metadata request settles its own pending flag */ }
    })();
    return () => { cancelled = true; };
  }, [JSON.stringify(canvasJobs.map(j => [j.job_id, j.output_handles])), typeGeneration]);

  const stalenessByGraphNode = executionAnalysis.data?.staleness ?? EMPTY_STALENESS;
  useEffect(() => {
    setNodes(current => applyStaleness(current, stalenessByGraphNode, effectiveConditionalRouting));
  }, [stalenessByGraphNode, effectiveConditionalRouting, setNodes]);

  const staleTotal = useMemo(
    () => (viewingSnapshot ? 0 : staleCount(stalenessByGraphNode, runtimeByGraphNode)),
    [viewingSnapshot, stalenessByGraphNode, runtimeByGraphNode],
  );

  // Pan/zoom to the earliest topologically-dirty node — the "start
  // rerunning here" jump. Also selects it so the inspector opens on
  // that node and the accent border highlights the card. See
  // canvas/staleness.ts::earliestDirtyId for the selection rule
  // (self_dirty with no self_dirty ancestor).
  const onLocateEarliestStale = useCallback(() => {
    if (!rfInstance) return;
    const target = earliestDirtyId(toGraph(), stalenessByGraphNode, runtimeByGraphNode);
    if (!target) return;
    const nd = rfInstance.getNode(target);
    if (!nd) return;
    const width = (nd.measured as { width?: number } | undefined)?.width ?? 220;
    const height = (nd.measured as { height?: number } | undefined)?.height ?? 100;
    const cx = nd.position.x + width / 2;
    const cy = nd.position.y + height / 2;
    const zoom = Math.max(0.75, rfInstance.getZoom());
    rfInstance.setCenter(cx, cy, { zoom, duration: 400 });
    setNodes((cur) => cur.map((n) => ({ ...n, selected: n.id === target })));
  }, [rfInstance, stalenessByGraphNode, runtimeByGraphNode, toGraph, setNodes]);

  const [workflowMissing, setWorkflowMissing] = useState(false);
  const autosave = useWorkflowFile({
    id: workflowId, snapshot: autosaveSnapshot, enabled: !viewingSnapshot && !workflowMissing,
    adopt: document => { setWorkflowMissing(false); setWorkflowName(document.name); fromGraph(document.graph); if (workflowId) invalidateWorkflowPreparations(workflowId); },
    missing: () => setWorkflowMissing(true),
    conflict: () => { setConflictSummary("并发编辑已按元素合并，当前本地修改优先。可重载放弃本地编辑。"); setConflictDialogOpen(true); },
  });

  saveRecipeRef.current = autosave.save;
  const onRun = useCallback(async () => {
    setRunning(true);
    try {
      // Paint the toolbar synchronously.  The save remains a correctness
      // gate for the snapshot, but no longer delays the user's feedback.
      await autosave.save();
      const wid = workflowIdRef.current;
      if (!wid) throw Error("保存后缺少工作流 ID");
      await cases.runSelected(wid);
    } catch (e) {
      if (
        e instanceof ApiError &&
        typeof e.detail === "object" &&
        e.detail &&
        "issues" in (e.detail as object)
      ) {
        const issues = (
          e.detail as { issues: Array<{ where: string; message: string }> }
        ).issues;
        alert(
          `Cannot run:\n\n${issues.map((i) => `  - ${i.where}: ${i.message}`).join("\n")}`,
        );
      }
      throw e;
    } finally {
      window.setTimeout(() => setRunning(false), 800);
    }
  }, [autosave.save, cases]);

  // "New workflow" is now a Gallery affordance; the toolbar navigates
  // back to the Gallery via onExitToGallery instead of clearing state
  // in-place.


  const openSnapshotRequest = useRef(0);
  const onOpenSnapshot = useCallback(async (snapshotId: string) => {
    const request = ++openSnapshotRequest.current;
    const wid = workflowIdRef.current;
    setSnapshotError(null);
    try {
      const snap = await getSnapshot(snapshotId);
      if (request !== openSnapshotRequest.current || wid !== workflowIdRef.current) return;
      setViewingSnapshot(snap);
      setSnapshotSelectedGraphNodeId(null);
      setSnapshotSelectedEdgeId(null);
      // The Runs section lives in the right sidebar now, not on the
      // canvas — no reason to hide it on open. Keeping it visible also
      // shows the ``currentSnapshotId`` highlight so the user always
      // knows which run they're looking at.
    } catch (e) {
      const msg = e instanceof ApiError ? `HTTP ${e.status}` : (e as Error).message;
      setSnapshotError(`could not open run: ${msg}`);
    }
  }, []);

  const onExitSnapshot = useCallback(() => {
    openSnapshotRequest.current++;
    setViewingSnapshot(null);
    setSnapshotSelectedGraphNodeId(null);
    setSnapshotSelectedEdgeId(null);
  }, []);

  const onRerunFromHere = useCallback(
    async (graphNodeId: string) => {
      if (!viewingSnapshot) return;
      try {
        const result = await rerunFromNode(viewingSnapshot.snapshot_id, graphNodeId);
        // Jump straight to viewing the new snapshot — the user is
        // watching for their re-run's progress. The old snapshot is
        // still there in Runs history if they need to reference it.
        void onOpenSnapshot(result.new_snapshot_id);
      } catch (e) {
        const detail =
          e instanceof ApiError && typeof e.detail === "object" && e.detail
            ? (e.detail as { detail?: string }).detail
            : null;
        throw new Error(detail ?? (e as Error).message);
      }
    },
    [viewingSnapshot, onOpenSnapshot],
  );

  const onLoad = useCallback(
    async (id: string) => {
      const existing = workflowLoadRef.current;
      if (existing?.id === id && !existing.abort.signal.aborted) return existing.promise;
      existing?.abort.abort();
      const abort = new AbortController();
      setWorkflowFileError("");
      const promise = (async () => {
        try {
          const w = await getWorkflowDraft(id, abort.signal);
          if (abort.signal.aborted) return;

          // Adopt the server revision before the first graph render so the
          // editor treats that render as its baseline, not a local edit.
          autosave.load(w);
          setWorkflowMissing(w.missing);
          setWorkflowId(w.workflow_id);
          setWorkflowName(w.name);
          setAwaitingInitialEvidence(true);
          setHydrating(true);
          if (workflowIdRef.current !== w.workflow_id) {
            setViewingSnapshot(null);
            setSnapshotSelectedGraphNodeId(null);
            setSnapshotSelectedEdgeId(null);
            setCanvasJobs([]);
            setEdgeIssues([]);
            resetAllNodeViewersForWorkflowRun();
            previewGenerationByNodeRef.current = {};
            previewWorkByKeyRef.current = {};
            previewSettledByKeyRef.current = {};
            setPreviewsByGraphNode({});
            setPreviewShardsByGraphNode({});
            setPreviewLoadingByGraphNode({});
            setPreviewFactsPendingByGraphNode({});
            setPreviewFactsFailedByGraphNode({});
            setPreviewFactsByGraphNode({});
            setPreviewLoadErrorsByGraphNode({});
          }
          setLatestSnapshotGraph(null);
          setLatestSnapshotId(null);
          setSnapshotRefreshTick(tick => tick + 1);
          fromGraph(w.graph);
          window.history.replaceState(null, "", `/w/${encodeURIComponent(w.workflow_id)}`);
        } catch (error) {
          if (abort.signal.aborted) return;
          setWorkflowFileError(String(error));
          if (error instanceof ApiError && error.status === 422 && error.message.includes("id does not match")) {
            setWorkflowMissing(true);
          }
          throw error;
        }
      })();
      workflowLoadRef.current = { id, abort, promise };
      try {
        await promise;
      } finally {
        if (workflowLoadRef.current?.promise === promise) workflowLoadRef.current = null;
      }
    },
    [fromGraph, autosave, resetAllNodeViewersForWorkflowRun],
  );

  // Load only the draft here. The revision-scoped analysis hook fetches
  // evidence for the mounted graph, and the catalogue upgrades placeholders.
  useEffect(() => () => workflowLoadRef.current?.abort.abort(), []);
  useEffect(() => {
    if (initialWorkflowId === workflowId) return;
    void onLoad(initialWorkflowId).catch((err) => {
      console.warn("could not open workflow", initialWorkflowId, err);
    });
  }, [initialWorkflowId, workflowId, reconnectTick, onLoad]);

  const isMobile = useIsMobilePortrait();

  // Slot subtrees — shared by the desktop grid and the mobile tab shell
  // so the two layouts render the exact same panel components (no cloned
  // mobile variants). The desktop grid still owns its splitters and grid
  // areas; the mobile shell just consumes these five slots verbatim.
  const topbarSlot = (
    <WorkflowToolbar
      workflowId={workflowId}
      name={workflowName}
      nodeCount={nodes.length}
      connected={connected}
      httpDegraded={cases.httpDegraded}
      running={running}
      summary={workflowId ? runSummary : null}
      onNameChange={setWorkflowName}
      onRun={onRun}
      onExitToGallery={onExitToGallery}
      saveStatus={autosave.status}
      onSaveRetry={autosave.save}
      onOpenPacks={() => {
        if (autosave.status !== "saved" && autosave.status !== "idle" && !window.confirm("当前草稿尚未保存，离开后未保存的编辑可能丢失。仍打开 Pack Manager？")) return;
        pushPath("/packs");
      }}
      onRecipeOpen={navigateToCanvas}
      onRecipeReload={async () => { if (!workflowId) return; const response = await fetch(`/api/workflows/${encodeURIComponent(workflowId)}/reload?canvas=true`, {method:"POST"}); if (!response.ok) throw Error(await response.text()); await onLoad(workflowId); }}
      staleCount={staleTotal}
      onLocateEarliestStale={onLocateEarliestStale}
    />
  );

  const contextMenuNode = nodeMenu ? nodes.find(node => node.id === nodeMenu.nodeId) ?? null : null;
  const contextMenuAlgorithm = contextMenuNode ? algorithmDataForNode(contextMenuNode) : null;
  const contextMenuRunning = ["pending", "assigned", "running", "orphaned"].includes(contextMenuAlgorithm?.runtime?.state ?? "");
  const contextMenuHasPack = Boolean(contextMenuAlgorithm?.pack.manifest_hash);
  const contextMenuHasResultVisualization = Boolean(contextMenuAlgorithm && (
    Object.values(contextMenuAlgorithm.previews ?? {}).some((target) => !target.deleted)
    || Object.values(contextMenuAlgorithm.previewShards ?? {}).some((shards) => shards.length > 0)
    || canvasJobs.some((job) => job.graph_node_id === contextMenuNode?.id && Object.keys(job.output_handles ?? {}).length > 0)
    || (contextMenuRunning && contextMenuAlgorithm.pack.node_viewers?.some((viewer) => viewer.history_output))
  ));

  const canvasContentSlot = (
    <>
      {workflowId && !viewingSnapshot && <CaseSelector key={workflowId} cases={cases} beforeRun={async () => { await autosave.save(); }} onOpenSnapshot={sid => void onOpenSnapshot(sid)} />}
      {workflowId && !viewingSnapshot && cases.matrixOpen && <CasesMatrix key={workflowId} workflowId={workflowId} cases={cases} previewNodes={casePreviewNodes} computeNodesById={computeNodesById}
        beforeRun={async () => { await autosave.save(); }} onOpen={sid => void onOpenSnapshot(sid)} />}
      {workflowFileError && <div role="alert">{workflowFileError}</div>}
      {autosave.error && <div role="alert">{autosave.error}</div>}
      {workflowMissing && <WorkflowFileRecovery id={workflowId ?? initialWorkflowId} mismatch={(workflowFileError + autosave.error).includes("id does not match")} onOpen={id => { setWorkflowMissing(false); void onLoad(id); }} onClose={() => setWorkflowMissing(false)} />}
      <AnalysisProfiler><CanvasContext.Provider value={resolvedCanvasContext}><ViewerBusScope key={viewingSnapshot?.snapshot_id ?? workflowId ?? "unsaved"}>
        {viewingSnapshot ? (
          <>
            <SnapshotBanner
              snapshot={viewingSnapshot}
              onBack={onExitSnapshot}
              onOpenSource={sid => void onOpenSnapshot(sid)}
              onRestored={() => {
                if (workflowId) void onLoad(workflowId);
                onExitSnapshot();
              }}
            />
            <SnapshotCanvas
              onPreviewData={setSnapshotPreviewData}
              snapshot={viewingSnapshot}
              catalog={catalog}
              selectedGraphNodeId={snapshotSelectedGraphNodeId}
              onSelectionChange={setSnapshotSelectedGraphNodeId}
              selectedEdgeId={snapshotSelectedEdgeId}
              onEdgeSelectionChange={setSnapshotSelectedEdgeId}
            />
          </>
        ) : (
          <CapabilityContext.Provider value={capabilityChecks.reports}>
          <ReactFlow
            nodes={nodes}
            edges={displayEdges}
            nodeTypes={NODE_TYPES}
            edgeTypes={edgeTypes}
            onNodesChange={onNodesChange as (c: NodeChange[]) => void}
            onEdgesChange={onEdgesChange}
            onBeforeDelete={onBeforeDelete}
            onNodesDelete={onNodesDelete}
            onNodeClick={onNodeClick}
            onNodeContextMenu={onNodeContextMenu}
            onConnect={onConnect}
            onConnectEnd={onConnectEnd}
            onInit={setRfInstance}
            panOnDrag={[0, 1]}
            // Explicitly preserve the former React Flow defaults. Trackpad
            // scrolling is handled above; Ctrl-wheel remains native pinch.
            zoomOnScroll
            zoomOnPinch
            preventScrolling
            onPaneContextMenu={(event) => {
              if (!(event.target instanceof Element) || !event.target.classList.contains("react-flow__pane")) return;
              event.preventDefault();
              setCreationAnchor({ x: event.clientX, y: event.clientY });
            }}
            deleteKeyCode="Backspace"
            fitView={fitInitialGraph}
            minZoom={dynamicMinZoom}
            maxZoom={4}
            proOptions={{ hideAttribution: true }}
          >
            <FrameSelectedShortcut nodeId={selectedNode?.id ?? null} />
            <CanvasControls className="nowheel" trackpadNavigation={trackpadNavigation}
              onToggleTrackpadNavigation={() => setTrackpadNavigation(current => !current)} />
            <CanvasToastAnchor />
            <Panel
              position="bottom-right"
              data-wheel-owner="local"
              style={{ marginBottom: minimapOpen ? 158 : 0 }}
            >
              <MinimapToggleButton
                open={minimapOpen}
                onToggle={() => setMinimapOpen((o) => !o)}
              />
            </Panel>
            {minimapOpen && <div data-wheel-owner="local" style={{ display: "contents" }}><MiniMap className="nowheel" pannable /></div>}
            <Background gap={20} color="var(--rf-grid)" />
          </ReactFlow>
          </CapabilityContext.Provider>
        )}
      </ViewerBusScope></CanvasContext.Provider></AnalysisProfiler>
      {creationAnchor && !viewingSnapshot && (
        <NodeCreationMenu key={`${creationAnchor.x},${creationAnchor.y}`} catalog={catalog} anchor={creationAnchor}
          onClose={closeCreationMenu} onCreate={choice => {
            createNodeAtScreen(creationAnchor, choice.kind === "leaf" ? choice.pack : choice.kind);
            closeCreationMenu();
          }} />
      )}
      {nodeMenu && contextMenuNode && !viewingSnapshot && (() => {
        const contextMenuNonJobBuiltin = Boolean(
          contextMenuAlgorithm && (
            isConstantName(contextMenuAlgorithm.pack.name)
            || isIfName(contextMenuAlgorithm.pack.name)
            || isPortalName(contextMenuAlgorithm.pack.name)
          ),
        );
        const contextMenuIsPortalIn = isPortalInNodeData(contextMenuAlgorithm);
        const contextMenuPortalTarget = isPortalOutNodeData(contextMenuAlgorithm)
          ? portalSourceIdFromParams(contextMenuAlgorithm?.params)
          : null;
        return (
        <NodeContextMenu
          key={`${nodeMenu.nodeId}:${nodeMenu.position.x},${nodeMenu.position.y}`}
          position={nodeMenu.position}
          canRun={contextMenuAlgorithm && !contextMenuNonJobBuiltin ? (contextMenuRunning ? Boolean(contextMenuAlgorithm.runtime?.job_id) : contextMenuHasPack) : false}
          running={contextMenuRunning}
          hasPack={contextMenuHasPack}
          onClose={() => setNodeMenu(null)}
          onDelete={() => onNodesDelete([contextMenuNode])}
          onDuplicate={() => duplicateNodeAtOffset(contextMenuNode)}
          onCreatePortalOutput={contextMenuIsPortalIn ? () => createPortalOutput(contextMenuNode.id) : undefined}
          onLocatePortalInput={
            contextMenuPortalTarget && nodes.some((n) => n.id === contextMenuPortalTarget)
              ? () => focusCanvasNode(contextMenuPortalTarget)
              : undefined
          }
          casePreviewNodes={casePreviewNodes}
          onToggleCasePreview={contextMenuAlgorithm && !contextMenuNonJobBuiltin ? role => {
            setCasePreviewNodes(current => {
              const next = { ...current };
              if (next[role] === contextMenuNode.id) delete next[role];
              else next[role] = contextMenuNode.id;
              return next;
            });
          } : undefined}
          nodeId={contextMenuNode.id}
          onReplace={contextMenuAlgorithm && !contextMenuNonJobBuiltin ? () => setReplacementNodeId(contextMenuNode.id) : undefined}
          onRun={contextMenuAlgorithm && !contextMenuNonJobBuiltin ? () => {
            if (contextMenuRunning) requestStopNode(contextMenuNode.id);
            else void dispatchRunNode(contextMenuNode.id).catch(error => {
              showToast({ tone: "error", message: error instanceof Error ? error.message : String(error) });
            });
          } : undefined}
          onRefreshVisualizations={contextMenuAlgorithm && !contextMenuNonJobBuiltin ? async () => {
            try {
              await refreshNodeVisualizations(contextMenuNode.id);
            } catch (error) {
              showToast({ tone: "error", message: `刷新结果可视化失败：${error instanceof Error ? error.message : String(error)}` });
            }
          } : undefined}
          canRefreshVisualizations={contextMenuHasResultVisualization}
          packHref={contextMenuAlgorithm && !contextMenuNonJobBuiltin ? `/packs?view=local&section=category&pack=${encodeURIComponent(`${contextMenuAlgorithm.pack.name}@${contextMenuAlgorithm.pack.version}`)}` : undefined}
        />
        );
      })()}
      {portalDeleteGuard && !viewingSnapshot && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="删除传送门入口确认"
          data-hl-portal-delete-guard=""
          style={{
            position: "fixed",
            inset: 0,
            zIndex: 1000,
            background: "rgba(0, 0, 0, 0.45)",
            display: "grid",
            placeItems: "center",
            padding: 16,
          }}
          onClick={() => setPortalDeleteGuard(null)}
        >
          <div
            style={{
              width: "min(440px, 100%)",
              background: "var(--surface-2)",
              border: "1px solid var(--border-strong)",
              borderRadius: "var(--radius-md)",
              boxShadow: "var(--shadow-lg, 0 12px 32px rgba(0,0,0,0.3))",
              padding: 16,
              color: "var(--text-body)",
              display: "flex",
              flexDirection: "column",
              gap: 12,
            }}
            onClick={(e) => e.stopPropagation()}
          >
            <div style={{ fontWeight: 600, fontSize: "var(--fs-md)", color: "var(--text)" }}>
              传送门入口仍有关联出口
            </div>
            <div style={{ fontSize: "var(--fs-xs)", lineHeight: 1.55, color: "var(--text-muted)" }}>
              {portalDeleteGuard.blockedPortals.map((item) => (
                <div key={item.portalInId} style={{ marginBottom: 4 }}>
                  入口 <code style={{ fontFamily: "var(--font-mono)", color: "var(--text)" }}>{item.portalInId}</code>{" "}
                  仍被 {item.outputIds.length} 个独立出口引用（
                  <code style={{ fontFamily: "var(--font-mono)", color: "var(--text)" }}>
                    {item.outputIds.join(", ")}
                  </code>
                  ）。删除入口不会静默级联删除出口，但这些出口会变为无效引用直到重选入口或被单独删除。
                </div>
              ))}
            </div>
            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, flexWrap: "wrap" }}>
              <button
                type="button"
                className="hl-button"
                data-hl-portal-delete-cancel=""
                onClick={() => setPortalDeleteGuard(null)}
              >
                取消（保留入口）
              </button>
              <button
                type="button"
                className="hl-button hl-button--ghost"
                data-hl-portal-delete-locate=""
                onClick={() => {
                  const firstOut = portalDeleteGuard.blockedPortals[0]?.outputIds[0];
                  setPortalDeleteGuard(null);
                  if (firstOut) focusCanvasNode(firstOut);
                }}
              >
                定位关联出口
              </button>
              <button
                type="button"
                className="hl-button"
                data-hl-portal-delete-confirm=""
                style={{ color: "var(--status-failed)", borderColor: "var(--status-failed)" }}
                onClick={() => {
                  const pending = portalDeleteGuard.pendingDelete;
                  setPortalDeleteGuard(null);
                  commitDeleteNodes(pending);
                }}
              >
                仅删除入口（保留出口）
              </button>
            </div>
          </div>
        </div>
      )}
      {replacementNode && replacementData && !viewingSnapshot && <AlgorithmReplacementDialog
        current={replacementData.pack}
        catalog={replacementRestricted ? [] : catalog}
        basis={activeEvidence?.pack ? "依据此节点已核对的完整接口声明；未修改画布。" : replacementData.replacementBaseline ? replacementData.replacementBasis : undefined}
        notice={replacementData.pack.name === 'k4d/ftgspp-init' && replacementData.pack.version === '0.1.7' ? '0.1.8 的空 eval_cameras 表示不留评估相机；接口兼容不代表参数语义完全相同。' : undefined}
        candidates={approvedReplacements}
        unavailableReason={replacementData.assembly ? "组合节点不能替换为算法。"
          : replacementRestricted ? "内置节点不能替换为算法。"
          : !replacementData.replacementBaseline
            ? activeEvidence?.pending ? "正在核对历史接口声明…" : activeEvidence?.reason ?? "缺少可验证的历史接口声明。"
            : undefined}
        getDisconnects={pack => planReplacement(pack)?.disconnects ?? null}
        onClose={() => setReplacementNodeId(null)} onSelect={pack => {
          const plan = planReplacement(pack);
          if (!plan) return;
          const removed = new Set(plan.disconnects.map(edge => edge.id));
          const wired = connectionContext.edges.filter(edge => edge.target === plan.candidate.id && !removed.has(edge.id))
            .map(edge => edge.targetHandle);
          const candidate = reconcileReplacementInputs(plan.candidate, wired);
          // React batches these updates in this event, so autosave sees one graph edit.
          setNodes(current => current.map(node => node.id === candidate.id ? candidate : node));
          if (removed.size) setEdges(current => current.filter(edge => !removed.has(edge.id)));
          setReplacementNodeId(null);
        }} />}
      {snapshotError && (
        <div
          style={{
            position: "absolute",
            top: 12,
            left: "50%",
            transform: "translateX(-50%)",
            background: "var(--error)",
            color: "var(--accent-fg)",
            padding: "6px 12px",
            borderRadius: "var(--radius-sm)",
            fontSize: "var(--fs-xs)",
            boxShadow: "var(--shadow-2)",
            zIndex: 10,
          }}
        >
          {snapshotError}
        </div>
      )}
    </>
  );

  const packsSlot = <PackPalette catalog={catalog} onRefresh={refreshCatalog} />;
  const onWorkflowVariablesChange = (declarations: VariableDeclarations, values: Record<string, unknown>, rename?: { from: string; to: string }) => {
    if (declarations !== variables) setVariables(declarations);
    const next = { ...cases.values };
    for (const [name, declaration] of Object.entries(declarations)) {
      const key = declaration.case_value_key || name;
      if (Object.hasOwn(values, name)) next[key] = values[name];
      else delete next[key];
    }
    if (Object.keys(next).length !== Object.keys(cases.values).length ||
        Object.entries(next).some(([key, value]) => !Object.is(value, cases.values[key]))) {
      cases.edit(next);
    }
    if (rename) setNodes(current => current.map(node => {
      const data = node.data as AlgorithmNodeData;
      if (!data.param_bindings) return node;
      return {...node, data: {...data, param_bindings: Object.fromEntries(
        Object.entries(data.param_bindings).map(([parameter, variable]) => [parameter, variable === rename.from ? rename.to : variable]),
      )}};
    }));
  };
  const deviceNames = logicalDevices(nodes.flatMap(n => {
    const data = algorithmNodeData(n.data);
    return data && !isConstantName(data.pack.name) && !isIfName(data.pack.name) ? [data.device ?? "default"] : [];
  }), workflowDevices.state?.bindings, addedDevices);
  const browseNodeForVariable = (variable: string) => {
    const bindings = workflowDevices.state?.bindings;
    // Wait for the workflow's bindings before treating a device as automatic.
    if (workflowId && !bindings) return undefined;
    const consumers = nodes.flatMap(node => {
      const data = algorithmNodeData(node.data);
      return data && Object.values(data.param_bindings ?? {}).includes(variable) ? [data] : [];
    });
    if (!consumers.length) {
      const target = bindings?.default;
      return target ? computeNodesById[target] : computeNodes.length === 1 ? computeNodes[0] : undefined;
    }

    const targets = new Set<string>();
    for (const data of consumers) {
      const target = bindings?.[data.device ?? "default"] ?? data.assigned_node_id;
      if (target) {
        if (!computeNodesById[target]) return undefined;
        targets.add(target);
      } else {
        // Analysis can pick among equivalent nodes by load. For browsing, each
        // consumer needs a unique target so the path has a stable filesystem.
        const pack = catalogByKey.get(`${data.pack.name}@${data.pack.version}`);
        const candidates = computeNodes.filter(node => pack?.node_ids.includes(node.node_id));
        if (candidates.length !== 1) return undefined;
        targets.add(candidates[0].node_id);
      }
    }
    return targets.size === 1 ? computeNodesById[[...targets][0]] : undefined;
  };
  const workflowVariablesSlot = !viewingSnapshot && <WorkflowVariables variables={variables} values={visibleCaseValues}
    browseNodeFor={browseNodeForVariable} onChange={onWorkflowVariablesChange}
    caseActions={cases.dirty ? {
      save: () => { void cases.save(cases.selected).catch(err => cases.reportActionError(err, "save")); },
      reload: () => { void cases.reloadValues(); },
    } : undefined} />;
  const workflowSlot = (
    <div className="hl-workflow-sidebar">
      {!viewingSnapshot && <WorkflowDevices key={workflowId} names={deviceNames} nodes={computeNodes} devices={workflowDevices}
        onAdd={name => setAddedDevices(current => [...current, name])} />}
      {!viewingSnapshot && workflowId && <WorkflowArtifactRoots key={`storage-${workflowId}`} nodes={computeNodes}
        bindings={workflowDevices.state?.bindings} artifactRoots={workflowArtifactRoots} />}
      {workflowVariablesSlot}
      <div className="hl-workflow-checks"><EnvironmentChecks checks={capabilityChecks} /></div>
      <section className="hl-workflow-analysis" role="status" data-analysis-state={executionAnalysis.status}>
        <strong>执行分析</strong>
        <p>{executionAnalysis.message || (viewingSnapshot ? "正在查看历史运行。" : "当前草稿分析已完成。")}</p>
      </section>
    </div>
  );

  const [runFocusRequest, setRunFocusRequest] = useState<{ snapshotId: string; nonce: number } | null>(null);
  useEffect(() => { setRunFocusRequest(null); }, [workflowId]);
  const showPreviewRun = (snapshotId: string) => {
    setRightTab("runs");
    setRunFocusRequest(previous => ({ snapshotId, nonce: (previous?.nonce ?? 0) + 1 }));
  };

  const runsSlot = workflowId ? (
    <RunsPanel
      focusRequest={runFocusRequest}
      workflowId={workflowId}
      onOpenSnapshot={(sid) => void onOpenSnapshot(sid)}
      currentSnapshotId={viewingSnapshot?.snapshot_id ??
        (cases.caseScoped ? cases.snapshot?.snapshot_id ?? null : latestSnapshotId)}
      draftDiff={draftDiff}
      refreshSignal={runsPanelRefreshToken}
      caseRuns={cases.data.attempts}
      caseNames={caseNames}
      selectedCaseId={cases.selected}
      selectedCaseName={selectedCaseName}
      onSnapshotDeleted={(sid) => {
        setRunsPanelRefreshToken((t) => t + 1);
        if (viewingSnapshot?.snapshot_id === sid) {
          onExitSnapshot();
        }
      }}
    />
  ) : null;
  const jobsSlot = (
    <RecentJobsPanel
      key={`${workflowId}:${jobsScope}:${jobsScope === "case" ? cases.selected : "*"}`}
      scoped={Boolean(workflowId) || cases.caseScoped || cases.data.cases.length > 1}
      scope={jobsScope}
      onScopeChange={setJobsScope}
      selectedCaseId={cases.selected}
      selectedCaseName={selectedCaseName}
      caseNames={caseNames}
      loading={workflowId ? scopedJobs.loading : false}
      jobs={workflowId ? scopedJobs.jobs : workflowJobs}
      onSelectGraphNode={onSelectGraphNode}
      currentWorkflowId={workflowId}
    />
  );
  const selectedAlgorithmData = selectedNode ? algorithmNodeData(selectedNode.data) : null;
  const selectedDeviceRoute = selectedAlgorithmData && deviceRoute(
    selectedAlgorithmData.device ?? "default", workflowDevices.state?.bindings, selectedAlgorithmData.assigned_node_id, computeNodesById,
  );
  const analysedDevice = executionAnalysis.isCurrent
    ? executionAnalysis.data?.graph.nodes.find(n => n.id === selectedNode?.id)?.assigned_node_id : null;
  const actualDevice = selectedDeviceRoute?.nodeId ?? analysedDevice ?? null;
  const assignmentSlot = !viewingSnapshot && selectedAlgorithmData ? (
    <div className="hl-compute-assignment">
      <label htmlFor="hl-logical-device">逻辑设备</label>
      <select id="hl-logical-device" value={selectedAlgorithmData.device ?? "default"}
        onChange={event => onInspectorChange({device: event.target.value})}>
        {deviceNames.map(name => <option key={name} value={name}>{name}</option>)}
      </select>
      <span>实际设备</span>
      <output aria-label="实际设备">{selectedDeviceRoute?.label}</output>
    </div>
  ) : null;
  const nodesSlot = <ComputeNodesPanel nodes={computeNodes} metricsByNode={metricsByNode} />;
  const dockSelection = viewingSnapshot
    ? snapshotSelectedGraphNodeId ?? snapshotSelectedEdgeId
    : selectedNode?.id ?? selectedEdge?.id;
  useEffect(() => {
    // Follow selection changes, without overriding a manually chosen tab on rerenders.
    setRightTab(dockSelection ? "inspector" : "runs");
  }, [dockSelection, Boolean(viewingSnapshot)]);

  const snapshotSelectedNode = viewingSnapshot && snapshotSelectedGraphNodeId
    ? viewingSnapshot.graph.nodes.find((n) => n.id === snapshotSelectedGraphNodeId) ?? null
    : null;
  const inspectorSlot = edgeInspectorProps ? (
    <EdgeInspector {...edgeInspectorProps} />
  ) : viewingSnapshot && snapshotSelectedNode && isCommentGraphNode(snapshotSelectedNode) ? (
    <div
      className="hl-node-inspector"
      style={{
        padding: "14px",
        height: "auto",
        fontSize: "var(--fs-sm)",
        color: "var(--text-body)",
        display: "flex",
        flexDirection: "column",
        boxSizing: "border-box",
        overflow: "visible",
        minHeight: "100%",
      }}
    >
      <section className="hl-inspector-summary" aria-label="Comment overview">
        <div
          className="hl-inspector-heading"
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            marginBottom: 12,
            gap: 12,
          }}
        >
          <div style={{ minWidth: 0, display: "flex", alignItems: "baseline", gap: 8 }}>
            <div
              style={{
                fontSize: "var(--fs-lg)",
                fontWeight: 600,
                lineHeight: 1.2,
                color: "var(--text)",
              }}
            >
              comment
            </div>
            <div
              style={{
                fontFamily: "var(--font-mono)",
                fontSize: "var(--fs-xs)",
                color: "var(--text-muted)",
              }}
            >
              snapshot
            </div>
          </div>
        </div>
      </section>
      <div className="hl-snapshot-comment-box" data-hl-snapshot-node-comment="">
        {normalizeNodeComment(snapshotSelectedNode.comment) ?? "（空注释）"}
      </div>
    </div>
  ) : viewingSnapshot && snapshotSelectedNode && isPortalGraphNode(snapshotSelectedNode) ? (
    <PortalInspector
      readOnly
      node={{
        id: snapshotSelectedNode.id,
        position: snapshotSelectedNode.position,
        data: {
          pack: isPortalInGraphNode(snapshotSelectedNode) ? portalInPresentation() : portalOutPresentation(),
          params: snapshotSelectedNode.params ?? {},
          comment: snapshotSelectedNode.comment ?? null,
        },
      }}
      nodes={viewingSnapshot.graph.nodes.map((gn) => ({
        id: gn.id,
        position: gn.position,
        data: {
          pack: isPortalInGraphNode(gn)
            ? portalInPresentation()
            : isPortalOutGraphNode(gn)
              ? portalOutPresentation()
              : undefined,
          kind: gn.kind,
          operation: gn.operation,
          params: gn.params ?? {},
        },
      }))}
      edges={viewingSnapshot.graph.edges.map((ge) => ({
        id: ge.id,
        source: ge.source,
        sourceHandle: ge.sourceHandle,
        target: ge.target,
        targetHandle: ge.targetHandle,
      }))}
      edgeTypeCtx={{
        nodes: viewingSnapshot.graph.nodes,
        edges: viewingSnapshot.graph.edges,
        catalogByKey,
      }}
      onFocusNode={(nid) => setSnapshotSelectedGraphNodeId(nid)}
    />
  ) : viewingSnapshot ? (
    <SnapshotNodeInspector
      graphNodeId={snapshotSelectedGraphNodeId}
      pack={snapshotSelectedPack}
      job={snapshotSelectedJob}
      frozenParams={snapshotSelectedNode?.params}
      frozenPortValues={snapshotSelectedNode?.port_values}
      frozenComment={snapshotSelectedNode?.comment ?? null}
      frozenConditional={
        snapshotSelectedGraphNodeId
          ? (viewingSnapshot.conditional_routing?.decisions[snapshotSelectedGraphNodeId] ?? snapshotSelectedNode?.conditional ?? null)
          : null
      }
      onRerunFromHere={viewingSnapshot.case_id ? undefined : onRerunFromHere}
      preview={snapshotPreviewData?.snapshotId === viewingSnapshot.snapshot_id && snapshotPreviewData.nodeId === snapshotSelectedGraphNodeId ?
        <CanvasContext.Provider value={resolvedCanvasContext}>
          <InspectorPreview key={`${snapshotPreviewData.snapshotId}:${snapshotPreviewData.nodeId}`} data={snapshotPreviewData.data} onShowRun={showPreviewRun} />
        </CanvasContext.Provider> : null}
    />
  ) : selectedNode && commentNodeData(selectedNode.data) ? (
    <div
      className="hl-node-inspector"
      style={{
        padding: "14px",
        height: "auto",
        fontSize: "var(--fs-sm)",
        color: "var(--text-body)",
        display: "flex",
        flexDirection: "column",
        boxSizing: "border-box",
        overflow: "visible",
        minHeight: "100%",
      }}
    >
      <section className="hl-inspector-summary" aria-label="Comment overview">
        <div
          className="hl-inspector-heading"
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            marginBottom: 12,
            gap: 12,
          }}
        >
          <div style={{ minWidth: 0, display: "flex", alignItems: "baseline", gap: 8 }}>
            <div
              style={{
                fontSize: "var(--fs-lg)",
                fontWeight: 600,
                lineHeight: 1.2,
                color: "var(--text)",
              }}
            >
              comment
            </div>
          </div>
        </div>
      </section>
      <NodeCommentField
        value={selectedNode.data.comment ?? ""}
        onChange={(comment) => onInspectorChange({ comment })}
      />
    </div>
  ) : selectedNode && (selectedNode.data as ViewNodeData).kind === "view" ? (
    <div
      className="hl-node-inspector"
      style={{
        padding: "14px",
        height: "auto",
        fontSize: "var(--fs-sm)",
        color: "var(--text-body)",
        display: "flex",
        flexDirection: "column",
        boxSizing: "border-box",
        overflow: "visible",
        minHeight: "100%",
      }}
    >
      <section className="hl-inspector-summary" aria-label="Node overview">
        <div
          className="hl-inspector-heading"
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            marginBottom: 12,
            gap: 12,
          }}
        >
          <div style={{ minWidth: 0, display: "flex", alignItems: "baseline", gap: 8 }}>
            <div
              style={{
                fontSize: "var(--fs-lg)",
                fontWeight: 600,
                lineHeight: 1.2,
                color: "var(--text)",
              }}
            >
              {(() => {
                const t = ((selectedNode.data as ViewNodeData).title ?? "").trim();
                return !t || t === "视图" || t === "视图贴纸" ? "visualize" : t;
              })()}
            </div>
            <div
              style={{
                fontFamily: "var(--font-mono)",
                fontSize: "var(--fs-xs)",
                color: "var(--text-muted)",
              }}
            >
              view
            </div>
          </div>
        </div>
      </section>
      <NodeCommentField
        value={(selectedNode.data as ViewNodeData).comment ?? ""}
        onChange={(comment) => onInspectorChange({ comment })}
      />
    </div>
  ) : selectedNode && selectedAlgorithmData && isPortalNodeData(selectedAlgorithmData) ? (
    <PortalInspector
      node={selectedNode}
      nodes={nodes}
      edges={edges}
      edgeTypeCtx={connectionContext}
      onRenamePortalIn={renamePortalIn}
      onCreatePortalOutput={createPortalOutput}
      onDeletePortalOutput={(outNode) => onNodesDelete([outNode])}
      onParamsChange={updateNodeParams}
      onCommentChange={(comment) => onInspectorChange({ comment })}
      onFocusNode={focusCanvasNode}
    />
  ) : !selectedNode || !selectedAlgorithmData ? (
    <p className="hl-dock-empty">Select a node or connection to inspect it.</p>
  ) : (
    <NodeInspector
      variables={variables}
      effectiveParams={executionAnalysis?.data?.graph.nodes.find(n => n.id === selectedNode.id)?.params}
      environmentParams={executionAnalysis?.data?.environment_params[selectedNode.id] ?? []}
      preparationStatus={executionAnalysis.message}
      inputSources={Object.fromEntries(edges.filter(e=>e.target===selectedNode.id).map(e=>[e.targetHandle ?? '', (nodes.find(n=>n.id===e.source)?.data as AlgorithmNodeData)?.pack?.name ?? e.source]))}
      onParamsChange={patch => updateNodeParams(selectedNode.id, patch)}
      pinnedParams={effectiveParameterPins(pinnedParams, selectedAlgorithmData.pack)}
      onTogglePin={names => setPinnedParams(current => toggleParameterPins(current, parameterPinKey(selectedAlgorithmData.pack), names, effectiveParameterPins(current, selectedAlgorithmData.pack)))}
      computeNodesById={computeNodesById}
      assignment={assignmentSlot}
      preview={<CanvasContext.Provider value={resolvedCanvasContext}>
        <InspectorPreview key={selectedNode.id} data={selectedAlgorithmData} onShowRun={showPreviewRun} />
      </CanvasContext.Provider>}
      selected={
        selectedNode && selectedAlgorithmData
          ? {
              id: selectedNode.id,
              algorithm_name: selectedAlgorithmData.pack.name,
              algorithm_version: selectedAlgorithmData.pack.version,
              position: {
                x: selectedNode.position.x,
                y: selectedNode.position.y,
              },
              param_bindings: selectedAlgorithmData.param_bindings,
              params:
                (
                  selectedAlgorithmData as AlgorithmNodeData & {
                    params?: Record<string, unknown>;
                  }
                ).params ?? {},
              port_values: selectedAlgorithmData.port_values,
              device: selectedAlgorithmData.device ?? "default",
              assigned_node_id: actualDevice,
              arrayed_toggle: Boolean(
                (
                  selectedAlgorithmData as AlgorithmNodeData & {
                    arrayed_toggle?: boolean;
                  }
                ).arrayed_toggle,
              ),
              parallelism: Math.max(
                1,
                Number(
                  (
                  selectedAlgorithmData as AlgorithmNodeData & {
                      parallelism?: number;
                    }
                  ).parallelism ?? 1,
                ),
              ),
              comment: selectedAlgorithmData.comment ?? null,
              conditional: selectedAlgorithmData.conditionalDecision ?? undefined,
            }
          : null
      }
      pack={selectedAlgorithmData?.pack ?? null}
      onChange={onInspectorChange}
    />
  );

  const conflictDialog = <WorkflowConflictDialog summary={conflictSummary} open={conflictDialogOpen} onClose={() => setConflictDialogOpen(false)} onReload={() => { autosave.discard(); window.location.reload(); }} />;

  // Mobile portrait: swap to the tab shell. Above the 900px breakpoint
  // ``isMobile`` is always false so this branch is dead code for
  // desktop — no CSS or grid changes leak into the wide layout.
  if (isMobile) {
    const mobileSelectionId =
      viewingSnapshot
        ? snapshotSelectedGraphNodeId ?? snapshotSelectedEdgeId ?? null
        : selectedNode?.id ?? selectedEdge?.id ?? null;
    return (
      <>
        {conflictDialog}
        <MobileShell
          inputFocusRequest={inputFocusRequest}
          runFocusRequest={runFocusRequest}
          topbar={topbarSlot}
          canvas={
            <div
              ref={rfWrapper}
              onDragOver={onDragOver}
              onDrop={onDrop}
              style={{ position: "absolute", inset: 0 }}
            >
              {canvasContentSlot}
            </div>
          }
          packs={packsSlot}
          nodes={nodesSlot}
          runs={runsSlot}
          jobs={jobsSlot}
          inspect={<div className="hl-mobile-inspector">{workflowVariablesSlot}{inspectorSlot}</div>}
          selectionId={mobileSelectionId}
          latestSnapshotId={latestSnapshotId}
        />
      </>
    );
  }

  return (
    <div
      className="hl-app-shell hl-workspace"
      style={{
        display: "grid",
        gridTemplateRows: `auto minmax(0, 1fr) 6px min(${bottomDock.value}px, 65vh)`,
        gridTemplateColumns: `${leftDock.value}px 6px minmax(0, 1fr) 6px ${rightDock.value}px`,
        gridTemplateAreas: `
          "top top top top top"
          "left left-split mid right-split right"
          "bottom-split bottom-split bottom-split right-split right"
          "bottom bottom bottom right-split right"
        `,
        height: "100vh",
        background: "var(--bg)",
        color: "var(--text-body)",
      }}
    >
      {conflictDialog}
      <div className="hl-topbar" style={{ gridArea: "top" }}>
        {topbarSlot}
      </div>

      <aside
        className="hl-panel hl-left-sidebar"
        style={{
          gridArea: "left",
          borderRight: "none",
          background: "var(--surface)",
          overflow: "hidden",
        }}
      >
        <div className="hl-dock-tabs" role="tablist" aria-label="Left dock"
          onKeyDown={event => {
            const keys = ["ArrowLeft", "ArrowRight", "Home", "End"];
            if (!keys.includes(event.key)) return;
            event.preventDefault();
            const tabs = ["workflow", "packs"] as const;
            const index = tabs.indexOf(leftTab);
            const next = event.key === "Home" ? tabs[0] : event.key === "End" ? tabs[tabs.length - 1]
              : tabs[(index + (event.key === "ArrowRight" ? 1 : tabs.length - 1)) % tabs.length];
            setLeftTab(next);
            document.getElementById(`hl-left-tab-${next}`)?.focus();
          }}>
          {(["workflow", "packs"] as const).map(tab => <button key={tab} type="button"
            role="tab" id={`hl-left-tab-${tab}`} aria-controls={`hl-left-panel-${tab}`}
            aria-selected={leftTab === tab} tabIndex={leftTab === tab ? 0 : -1}
            onClick={() => setLeftTab(tab)}>{tab === "workflow" ? "Workflow" : "Packs"}</button>)}
        </div>
        <div className="hl-dock-panel" role="tabpanel" id="hl-left-panel-workflow"
          aria-labelledby="hl-left-tab-workflow" hidden={leftTab !== "workflow"}>{workflowSlot}</div>
        <div className="hl-dock-panel" role="tabpanel" id="hl-left-panel-packs"
          aria-labelledby="hl-left-tab-packs" hidden={leftTab !== "packs"}>{packsSlot}</div>
      </aside>

      <div style={{ gridArea: "left-split", minHeight: 0 }}>
        <Splitter
          label="Resize packs panel"
          onResize={leftDock.resize}
          onReset={leftDock.reset}
          orientation="vertical"
        />
      </div>

      <main
        ref={rfWrapper}
        onDragOver={onDragOver}
        onDrop={onDrop}
        style={{ gridArea: "mid", position: "relative", overflow: "hidden" }}
      >
        {canvasContentSlot}
      </main>

      <div style={{ gridArea: "right-split", minHeight: 0 }}>
        <Splitter
          label="Resize inspector sidebar"
          onResize={rightDock.resize}
          onReset={rightDock.reset}
          orientation="vertical"
          reverse
        />
      </div>

      <aside className="hl-panel hl-inspector-sidebar" style={{ gridArea: "right" }}>
        <div className="hl-dock-tabs" role="tablist" aria-label="Right dock"
          onKeyDown={event => {
            const keys = ["ArrowLeft", "ArrowRight", "Home", "End"];
            if (!keys.includes(event.key)) return;
            event.preventDefault();
            const tabs = ["inspector", "runs"] as const;
            const index = tabs.indexOf(rightTab);
            const next = event.key === "Home" ? tabs[0] : event.key === "End" ? tabs[tabs.length - 1]
              : tabs[(index + (event.key === "ArrowRight" ? 1 : tabs.length - 1)) % tabs.length];
            setRightTab(next);
            document.getElementById(`hl-dock-tab-${next}`)?.focus();
          }}>
          {(["inspector", "runs"] as const).map(tab => <button key={tab} type="button"
            role="tab" id={`hl-dock-tab-${tab}`} aria-controls={`hl-dock-panel-${tab}`}
            aria-selected={rightTab === tab} tabIndex={rightTab === tab ? 0 : -1}
            onClick={() => setRightTab(tab)}>{tab === "inspector" ? "Inspector" : "Runs"}</button>)}
        </div>
        <div className="hl-dock-panel" role="tabpanel" id="hl-dock-panel-inspector"
          aria-labelledby="hl-dock-tab-inspector" hidden={rightTab !== "inspector"}>
          <div className="hl-sidebar-content">{inspectorSlot}</div>
        </div>
        <div className="hl-dock-panel" role="tabpanel" id="hl-dock-panel-runs"
          aria-labelledby="hl-dock-tab-runs" hidden={rightTab !== "runs"}>
          {runsSlot ?? <p className="hl-dock-empty">Open a workflow to view its runs.</p>}
        </div>
      </aside>
      <div style={{ gridArea: "bottom-split", minWidth: 0 }}>
        <Splitter label="Resize compute panel" onResize={bottomDock.resize}
          onReset={bottomDock.reset} orientation="horizontal" reverse />
      </div>
      <BottomDock nodes={nodesSlot} jobs={jobsSlot} />
    </div>
  );
}

// REST /api/jobs summary → panel row. Keeps the two shapes decoupled so a
// future backend change (e.g. richer job metadata) doesn't force a rewrite.
function jobToRow(j: JobSummary): RecentJobRow {
  const row: RecentJobRow = {
    job_id: j.job_id,
    snapshot_id: j.snapshot_id ?? null,
    case_id: j.case_id ?? null,
    algorithm_name: j.algorithm_name,
    algorithm_version: j.algorithm_version,
    state: j.state,
    graph_node_id: j.graph_node_id,
    progress: j.progress,
    created_ts: j.created_ts,
    updated_ts: j.updated_ts,
    started_ts: j.started_ts ?? null,
    parent_job_id: j.parent_job_id ?? null,
    shard_element_id: j.shard_element_id ?? null,
    expected_shards: j.expected_shards ?? null,
    shard_element_ids: j.shard_element_ids ?? null,
    fail_reason: j.fail_reason,
  };
  (row as unknown as { workflow_id?: string }).workflow_id = j.workflow_id;
  return row;
}

// Silence "unused" warnings for the useReactFlow hook — we may end up using
// it in a follow-up (e.g. programmatic viewport control) and want it available.
void useReactFlow;
