import { packageCatalogIndex } from "../packageIdentity";
import { packDisplayNames } from "../packs/packDisplayName";
import { isConstantName, constantPresentation } from "./constants";
import { isIfGraphNode, ifPresentation } from "./conditional";
import { isPortalInGraphNode, isPortalOutGraphNode, portalInPresentation, portalOutPresentation, resolveThroughPortals } from "./portals";
import { ExecutableNode } from "./AssemblyNode";
import { ASSEMBLE, assemblyPresentation } from "./assembly";
import { FrameSelectedShortcut } from "./FrameSelectedShortcut";
import { CanvasControls } from "./CanvasControls";
import { useDynamicMinZoom } from "./canvasZoom";
// Read-only xyflow canvas that renders a past run's frozen graph.
//
// Same node cards, same edges, same positions as the draft — but
// dragging, connecting, and deletion are disabled at the ReactFlow
// level. Selection is enabled so clicking a node updates the bottom
// SnapshotNodeInspector.
//
// State that differs from the draft canvas:
//   * runtime badges come from the snapshot's jobs (by graph_node_id),
//     not the live WS stream — a done run stays "done" forever.
//   * assigned_node_id is taken from the frozen graph, so if the
//     compute node has since been rotated out, the badge still shows
//     the id that produced this artifact (matches "what did this run
//     look like?").
//   * preview drawers work here too — output_handles from each job are
//     resolved to proxy URLs via /api/handles/{id} on mount, then wired
//     into the same AlgorithmNode expand caret + Preview components the
//     draft canvas uses. Toggle state is local to this component (via
//     the AlgorithmNodeData.onPreviewToggle callback) so it doesn't
//     leak into App's draft-scoped preview state.
//
// If a handle can't be resolved (handle GC'd, node offline, etc.) the
// port is silently omitted from the caret and no drawer is offered.
// Handles that resolve but whose bytes fail to stream still get a
// drawer — each viewer component renders its own load-failed state.

import { CanvasToastAnchor } from "../ui/Toast";
import { NODE_VIEWER_CLOSED, NODE_VIEWER_OPEN } from "./NodePreviews";
import {
  computePreviewNodeOrder,
  previewWorkPriority,
  setActiveHandlePriorities,
  sortPreviewWork,
} from "./previewLoadOrder";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Background,
  MiniMap,
  Panel,
  ReactFlow,
  useEdgesState,
  useNodesState,
  useUpdateNodeInternals,
  type Edge,
  type EdgeMouseHandler,
  type EdgeProps,
  type Node,
  type NodeChange,
  type NodeMouseHandler,
} from "@xyflow/react";
import type {
  CatalogPack,
  SnapshotDetail,
  SnapshotJob,
} from "../wire";
import { getHandle, patchSnapshotGraphNodeCosmetic } from "../api";
import {
  type AlgorithmNodeData,
  type NodeRuntime,
  type PreviewTarget,
} from "./AlgorithmNode";
import { CommentNode, type CommentNodeData } from "./CommentNode";
import { ViewNode, type ViewNodeData } from "./ViewNode";
import { isCommentGraphNode, isNonExecutingGraphNode, isViewGraphNode } from "./nodeMeta";
import { MinimapToggleButton } from "./MinimapToggleButton";
import { aggregateJobsToRuntime } from "./nodeRuntime";
import { TypedEdge, type TypedEdgeData } from "./TypedEdge";
import { effectiveOutputType, formatTypeLabel, formatTypeLabelLong } from "./edgeLabels";
import { seedEdgeSummaryFacts } from "./edgeSummaryCache";
import { CanvasContext, useCanvasContext } from "./CanvasContext";

const NODE_TYPES = { algorithm: ExecutableNode, view: ViewNode, comment: CommentNode };

export interface SnapshotCanvasProps {
  snapshot: SnapshotDetail;
  onPreviewData?: (value: { snapshotId: string; nodeId: string; data: AlgorithmNodeData } | null) => void;
  catalog: CatalogPack[];
  // Currently-selected graph_node_id (drives the bottom inspector) —
  // owned by App so it can also drive the inspector.
  selectedGraphNodeId: string | null;
  onSelectionChange: (graphNodeId: string | null) => void;
  // Currently-selected edge id — same reason as ``selectedGraphNodeId``:
  // lifting it here lets the App-owned bottom panel switch between the
  // NodeInspector and the EdgeInspector without cross-referencing
  // xyflow's internal state.
  selectedEdgeId: string | null;
  onEdgeSelectionChange: (edgeId: string | null) => void;
}

export function SnapshotCanvas({
  snapshot,
  onPreviewData,
  catalog,
  selectedGraphNodeId,
  onSelectionChange,
  selectedEdgeId,
  onEdgeSelectionChange,
}: SnapshotCanvasProps) {
  const canvasContext = useCanvasContext();
  const [previewOpenByGraphNode, setPreviewOpenByGraphNode] = useState<
    Record<string, string | null>
  >({});
  const previewNodeOrder = useMemo(
    () =>
      computePreviewNodeOrder(
        snapshot.graph.nodes.map((gn) => ({
          id: gn.id,
          kind: isViewGraphNode(gn) ? "view" : isCommentGraphNode(gn) ? "comment" : "algorithm",
          position: gn.position,
          previewOpen: Boolean(
            previewOpenByGraphNode[gn.id] ??
              (gn as { preview_open?: string | null }).preview_open,
          ),
        })),
        snapshot.graph.edges,
      ),
    [snapshot.graph.nodes, snapshot.graph.edges, previewOpenByGraphNode],
  );
  const previewNodeOrderRef = useRef(previewNodeOrder);
  previewNodeOrderRef.current = previewNodeOrder;
  // A snapshot has its own graph, so its collision set must not inherit the
  // currently-open draft's labels.
  const snapshotCanvasContext = useMemo(() => ({
    ...canvasContext,
    packDisplayName: packDisplayNames(snapshot.graph.nodes.flatMap(node => node.algorithm_name ? [node.algorithm_name] : [])),
    previewLoadRankByNodeId: previewNodeOrder.rankByNodeId,
  }), [canvasContext, snapshot.graph.nodes, previewNodeOrder]);
  // Index the catalog by (name, version) so pack lookup for each snapshot
  // node is O(1). If the pack has been uninstalled since the run we still
  // render the node — just with a stub pack (empty ports) and the real
  // metadata comes from the job's algorithm_name/version fields.
  const catalogByKey = useMemo(() => {
    return packageCatalogIndex(catalog);
  }, [catalog]);

  // Preview-job picker: for a fan-out slot (parent + N shards on the
  // same graph_node_id) prefer the parent so the drawer resolves the
  // aggregated arrayed<T> output, not one shard's slice. list_by_snapshot
  // orders jobs by created_ts ASC and the parent is created before its
  // shards, so first-write-wins here picks the parent.
  const jobsByGraphNodeId = useMemo(() => {
    const m = new Map<string, SnapshotJob>();
    for (const j of snapshot.jobs) {
      if (!j.graph_node_id) continue;
      if (m.has(j.graph_node_id)) continue;
      m.set(j.graph_node_id, j);
    }
    return m;
  }, [snapshot.jobs]);

  // Node runtime = aggregate over all jobs for the slot (any-failed →
  // failed; any-in-flight → running; all-done → done). Without this,
  // a single failed shard would silently disappear if some later shard
  // for the same slot overwrote it via last-write-wins.
  const runtimeByGraphNodeId = useMemo(
    () => aggregateJobsToRuntime(snapshot.jobs),
    [snapshot.jobs],
  );

  // Local preview state. Resolved on snapshot change from each job's
  // output_handles; toggle state is a plain map. Both are local (not
  // App-scoped) so opening a drawer here doesn't leak into the draft.
  const [previewsByGraphNode, setPreviewsByGraphNode] = useState<
    Record<string, Record<string, PreviewTarget>>
  >({});
  const [minimapOpen, setMinimapOpen] = useState(false);
  const previewSave = useRef(Promise.resolve());

  useEffect(() => {
    // Preview-drawer state comes from each snapshot's own frozen
    // ``graph.nodes[i].preview_open`` — historical snapshots keep the
    // drawer state that was set when they were taken (or updated
    // later via ``PATCH /api/snapshots/{sid}/graph-nodes/{gnid}/
    // cosmetic``), which matches the cosmetic-is-per-snapshot half of
    // the field classification (see docs/workflow-schema.md).
    const initialOpen: Record<string, string | null> = {};
    for (const gn of snapshot.graph.nodes) {
      const raw = (gn as { preview_open?: string | null }).preview_open;
      if (raw) initialOpen[gn.id] = raw;
    }
    setPreviewOpenByGraphNode(initialOpen);
  }, [snapshot.snapshot_id, snapshot.graph.nodes]);

  useEffect(() => {
    // Job and catalog refreshes only change the available preview targets.
    setPreviewsByGraphNode({});
    // Seed the edge-chip summary cache from the backend's inline
    // ``latest_run.output_handles`` payload so the first paint of
    // every chip carries the right ``image[cam:21]`` counts without a
    // per-edge ``/api/handles/{id}/summary`` round-trip. Same idea as
    // App.tsx's draft-canvas seed — kept here for read-only snapshot
    // views which do their own hydration.
    for (const gn of snapshot.graph.nodes) {
      const outputs = gn.latest_run?.output_handles;
      if (!outputs) continue;
      for (const oh of Object.values(outputs)) {
        seedEdgeSummaryFacts(oh.handle_id, oh);
      }
    }

    let cancelled = false;

    // Only ports that (a) the pack declares as previewable and (b) have
    // a handle in this run are worth resolving. Skipping the rest avoids
    // 404 storms against handles the frontend would never render anyway.
    type Work = {
      graphNodeId: string;
      portName: string;
      handleId: string;
    };
    const work: Work[] = [];
    for (const gn of snapshot.graph.nodes) {
      if (isNonExecutingGraphNode(gn)) continue;
      const pack = catalogByKey.get(`${gn.algorithm_name}@${gn.algorithm_version}`);
      if (!pack) continue;
      const job = jobsByGraphNodeId.get(gn.id);
      const outputs = job?.output_handles;
      if (!outputs) continue;
      for (const [portName, handleId] of Object.entries(outputs)) {
        work.push({ graphNodeId: gn.id, portName, handleId });
      }
    }

    if (work.length === 0) return;

    const order = previewNodeOrderRef.current;
    const orderedWork = sortPreviewWork(work, order);
    setActiveHandlePriorities(
      orderedWork.map((w) => [w.handleId, previewWorkPriority(w, order)]),
    );

    void Promise.allSettled(
      orderedWork.map(async (w) => {
        try {
          const info = await getHandle(
            w.handleId,
            false,
            previewWorkPriority(w, order),
          );
          if (cancelled) return;
          const target: PreviewTarget = {
            snapshot_id: snapshot.snapshot_id,
            port_name: w.portName,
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
          setPreviewsByGraphNode((prev) => ({
            ...prev,
            [w.graphNodeId]: {
              ...(prev[w.graphNodeId] ?? {}),
              [w.portName]: target,
            },
          }));
        } catch (err) {
          // Handle GC'd, node offline, permissions — either way the port
          // just won't get an expand caret. Log for diagnostics and move
          // on; other ports on the same run still resolve.
          console.warn(
            "snapshot handle lookup failed",
            { handleId: w.handleId, graphNodeId: w.graphNodeId, port: w.portName },
            err,
          );
        }
      }),
    );

    return () => {
      cancelled = true;
    };
  }, [snapshot, catalogByKey, jobsByGraphNodeId]);

  // Toggle callback threaded onto every node via data — AlgorithmNode
  // detects this and calls it instead of firing the App-level DOM event.
  // Persists cosmetic-only to the snapshot itself so re-opening this
  // run shows the same drawer state (matches cosmetic-per-snapshot in
  // docs/workflow-schema.md).
  const togglePreview = useCallback(
    (graphNodeId: string, portName: string | null) => {
      setPreviewOpenByGraphNode((prev) => ({ ...prev, [graphNodeId]: portName }));
      // Older gateways replace a stale copy of the entire snapshot graph
      // when cosmetic writes overlap. Keep the node viewer interactive there.
      if (!snapshot.snapshot_cosmetics_atomic &&
          (portName === NODE_VIEWER_CLOSED || portName === NODE_VIEWER_OPEN)) {
        return;
      }
      // Send in click order so a slower request cannot restore an older
      // choice. The endpoint reads and writes the snapshot's entire graph.
      previewSave.current = previewSave.current
        .then(async () => {
          await patchSnapshotGraphNodeCosmetic(snapshot.snapshot_id, graphNodeId, {
            preview_open: portName,
          });
        })
        .catch((err) => console.warn("snapshot preview_open patch failed", err));
    },
    [snapshot.snapshot_id, snapshot.snapshot_cosmetics_atomic],
  );

  // Build the xyflow nodes/edges from the frozen graph. Runtime badge
  // and preview state are baked in per-render — nothing else streams
  // into this canvas.
  const initial = useMemo(() => {
    const rfNodes: Node<any>[] = snapshot.graph.nodes.map((gn) => {
      if (isCommentGraphNode(gn)) {
        return {
          id: gn.id,
          type: "comment",
          position: gn.position,
          selected: gn.id === selectedGraphNodeId,
          data: { kind: "comment", comment: gn.comment ?? null, readOnly: true } as CommentNodeData,
        };
      }
      if (isViewGraphNode(gn)) {
        const edge = snapshot.graph.edges.find((e) => e.target === gn.id && e.targetHandle === "in");
        const resolved = edge
          ? resolveThroughPortals(snapshot.graph.nodes, snapshot.graph.edges, edge.source, edge.sourceHandle)
          : null;
        const srcId = resolved?.nodeId ?? edge?.source;
        const srcPort = resolved?.port ?? edge?.sourceHandle ?? "";
        const target = edge && srcId ? previewsByGraphNode[srcId]?.[srcPort] ?? null : null;
        return {
          id: gn.id,
          type: "view",
          position: gn.position,
          dragHandle: ".hl-view-drag-handle",
          selected: gn.id === selectedGraphNodeId,
          data: { kind: "view", title: gn.title ?? "视图", comment: gn.comment ?? null, target } as ViewNodeData,
        };
      }
      const declaration = isIfGraphNode(gn)
        ? ifPresentation()
        : isPortalInGraphNode(gn)
          ? portalInPresentation()
          : isPortalOutGraphNode(gn)
            ? portalOutPresentation()
            : catalogByKey.get(`${gn.algorithm_name}@${gn.algorithm_version}`) ??
              (isConstantName(gn.algorithm_name)
                ? constantPresentation(gn.algorithm_name.endsWith("vec3-array"))
                : gn.algorithm_name === ASSEMBLE
                  ? assemblyPresentation()
                  : stubPack(gn.algorithm_name, gn.algorithm_version));
      const snapRouting = snapshot.conditional_routing ?? null;
      const snapInactiveNodes = snapRouting ? new Set(snapRouting.inactive_nodes) : null;
      // Historical parameter labels may use today's schema, never its defaults,
      // and always retain the frozen snapshot's exact algorithm version.
      const pack = {
        ...declaration,
        version: gn.algorithm_version || declaration.version,
        params: Object.fromEntries(
          Object.entries(declaration.params).map(([name, spec]) => [name, { ...spec, default: undefined }]),
        ),
      };
      const runtime: NodeRuntime | undefined = runtimeByGraphNodeId[gn.id];
      return {
        id: gn.id,
        type: "algorithm",
        position: gn.position,
        selected: gn.id === selectedGraphNodeId,
        data: {
          pack,
          assembly: gn.assembly,
          arrayed_toggle: gn.arrayed_toggle,
          device: gn.device,
          assigned_node_id: gn.assigned_node_id,
          params: gn.params,
          param_bindings: gn.param_bindings,
          port_values: gn.port_values,
          runtime,
          previews: previewsByGraphNode[gn.id],
          previewOpen: previewOpenByGraphNode[gn.id] ?? null,
          comment: gn.comment ?? null,
          branchInactive: snapInactiveNodes ? snapInactiveNodes.has(gn.id) : false,
          conditionalDecision: snapRouting?.decisions[gn.id] ?? gn.conditional ?? null,
          onPreviewToggle: (portName: string | null) =>
            togglePreview(gn.id, portName),
          // Snapshot view is read-only — "run this node" from a frozen
          // past snapshot has no clean meaning (it would create a new
          // run on the current draft head, not resurrect this snapshot).
          // The Run button in PreviewPlaceholder hides on this flag.
          readOnly: true,
          pinnedParams: snapshot.graph.pinned_params?.[`${gn.algorithm_name}@${gn.algorithm_version}`] ?? (isConstantName(gn.algorithm_name) ? Object.keys(pack.params) : []),
        },
      };
    });
    const snapRouting = snapshot.conditional_routing ?? null;
    const snapInactiveEdges = snapRouting ? new Set(snapRouting.inactive_edges) : null;
    const rfEdges: Edge<TypedEdgeData>[] = snapshot.graph.edges.map((e) => {
      const type = effectiveOutputType(e.source, e.sourceHandle, {
        nodes: snapshot.graph.nodes,
        edges: snapshot.graph.edges,
        catalogByKey,
      });
      // Snapshot mode: the source handle id is frozen in the job row's
      // output_handles map (null when the source job didn't run or
      // didn't emit an output). TypedEdge uses this to lazy-load
      // summary facts on hover.
      const resolvedSrc = resolveThroughPortals(
        snapshot.graph.nodes,
        snapshot.graph.edges,
        e.source,
        e.sourceHandle,
      );
      const srcNodeId = resolvedSrc?.nodeId ?? e.source;
      const srcPort = resolvedSrc?.port ?? e.sourceHandle;
      const srcJob = snapshot.jobs.find((j) => j.graph_node_id === srcNodeId);
      const handleId = srcJob?.output_handles?.[srcPort] ?? null;
      const branchInactive = snapInactiveEdges ? snapInactiveEdges.has(e.id) : false;
      const targetDec = snapRouting?.decisions[e.target];
      const branchSelected = Boolean(
        !branchInactive &&
        targetDec?.status === "resolved" &&
        targetDec.selected_port === e.targetHandle,
      );
      return {
        id: e.id,
        source: e.source,
        sourceHandle: e.sourceHandle,
        target: e.target,
        targetHandle: e.targetHandle,
        type: "typed",
        selected: e.id === selectedEdgeId,
        data: {
          label: formatTypeLabel(type),
          labelLong: formatTypeLabelLong(type),
          edgeType: type,
          handleId,
          branchInactive,
          branchSelected,
        },
      };
    });
    return { nodes: rfNodes, edges: rfEdges };
    // Selection is applied per-render below, so it's intentionally NOT
    // in the dep list here — otherwise every selection change would
    // rebuild the whole node array. previews/previewOpen ARE deps: they
    // control the expand caret + drawer visibility, so we do want a
    // rebuild when they change.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    snapshot,
    catalogByKey,
    runtimeByGraphNodeId,
    previewsByGraphNode,
    previewOpenByGraphNode,
    togglePreview,
  ]);

  useEffect(() => {
    const selected = initial.nodes.find(node => node.id === selectedGraphNodeId && node.type === "algorithm");
    onPreviewData?.(selected ? { snapshotId: snapshot.snapshot_id, nodeId: selected.id, data: selected.data as AlgorithmNodeData } : null);
  }, [initial.nodes, selectedGraphNodeId, snapshot.snapshot_id, onPreviewData]);

  const [nodes, setNodes, onNodesChange] = useNodesState<Node<AlgorithmNodeData>>(
    initial.nodes,
  );
  const [edges, setEdges, onEdgesChange] =
    useEdgesState<Edge<TypedEdgeData>>(initial.edges);

  const updateNodeInternals = useUpdateNodeInternals();

  // Re-seed when we switch to a different snapshot (or the catalog
  // changes and pack labels need refreshing).
  useEffect(() => {
    // Preview metadata can settle without changing DOM size. Keep React Flow's
    // measurements: ResizeObserver need not fire again for a data-only refresh,
    // and dropping measured sizes can otherwise hide connected edges.
    setNodes((current) => {
      const measured = new Map(current.map((node) => [node.id, node.measured]));
      return initial.nodes.map((node) => ({ ...node, measured: measured.get(node.id) }));
    });
    setEdges(initial.edges);
  }, [initial, setNodes, setEdges]);

  // Re-seeding can clear handle bounds even when the DOM has not resized.
  // Measure after the new card/frame commits, including same-ID snapshot switches.
  useEffect(() => {
    const frame = requestAnimationFrame(() => updateNodeInternals(initial.nodes.map(n => n.id)));
    return () => cancelAnimationFrame(frame);
  }, [initial, updateNodeInternals]);

  // Reflect the App-owned selection state onto xyflow's per-node
  // ``selected`` flag. This keeps the inspector's selection and the
  // canvas's blue outline in sync even when selection changes come from
  // outside (e.g. clicking a run row that jumps you to a specific node).
  useEffect(() => {
    setNodes((current) =>
      current.map((n) =>
        n.selected === (n.id === selectedGraphNodeId)
          ? n
          : { ...n, selected: n.id === selectedGraphNodeId },
      ),
    );
  }, [selectedGraphNodeId, setNodes]);

  // Same for edge selection so the accent-highlighted stroke reflects
  // App-owned state (needed for e.g. programmatic edge selection).
  useEffect(() => {
    setEdges((current) =>
      current.map((e) =>
        e.selected === (e.id === selectedEdgeId)
          ? e
          : { ...e, selected: e.id === selectedEdgeId },
      ),
    );
  }, [selectedEdgeId, setEdges]);

  // Reverse sync: publish xyflow's own edge selection back up to the
  // App so wire clicks (routed through xyflow's internal onEdgesChange
  // handler) reach the bottom inspector uniformly.
  useEffect(() => {
    const sel = edges.find((e) => e.selected)?.id ?? null;
    if (sel !== selectedEdgeId) onEdgeSelectionChange(sel);
  }, [edges, selectedEdgeId, onEdgeSelectionChange]);

  // Chip click callback passed to TypedEdge — mirrors onEdgeClick so
  // chip and wire clicks both go through the App-owned selection state.
  const onSelectEdge = useCallback(
    (id: string) => {
      onEdgeSelectionChange(id);
      onSelectionChange(null);
    },
    [onEdgeSelectionChange, onSelectionChange],
  );
  const edgeTypes = useMemo(
    () => ({
      typed: (props: EdgeProps) => (
        <TypedEdge {...props} onSelect={onSelectEdge} />
      ),
    }),
    [onSelectEdge],
  );

  const onNodeClick: NodeMouseHandler = (_evt, node) => {
    onSelectionChange(node.id);
    onEdgeSelectionChange(null);
  };
  const onEdgeClick: EdgeMouseHandler = (_evt, edge) => {
    onEdgeSelectionChange(edge.id);
    onSelectionChange(null);
  };
  const onPaneClick = () => {
    onSelectionChange(null);
    onEdgeSelectionChange(null);
  };

  const [flowElement, setFlowElement] = useState<HTMLDivElement | null>(null);
  const dynamicMinZoom = useDynamicMinZoom(flowElement, nodes);

  return (
    <CanvasContext.Provider value={snapshotCanvasContext}><ReactFlow
      ref={setFlowElement}
      nodes={nodes}
      edges={edges}
      nodeTypes={NODE_TYPES}
      edgeTypes={edgeTypes}
      onNodesChange={onNodesChange as (c: NodeChange[]) => void}
      onEdgesChange={onEdgesChange}
      onNodeClick={onNodeClick}
      onEdgeClick={onEdgeClick}
      onPaneClick={onPaneClick}
      // Read-only affordances: no drag, no connect, no deletion. We
      // still leave elementsSelectable=true (the default) because the
      // whole point of the snapshot view is to inspect nodes and edges.
      // ``edgesFocusable`` stays off (keyboard-focus / delete-key on
      // edges is a draft affordance), but the edge stays *selectable*
      // via ``onEdgeClick`` above.
      nodesDraggable={false}
      nodesConnectable={false}
      edgesFocusable={false}
      deleteKeyCode={null}
      fitView
      minZoom={dynamicMinZoom}
      maxZoom={4}
      proOptions={{ hideAttribution: true }}
    >
      {/* Toggle Panel + MiniMap both anchor bottom-right; when the
          minimap is expanded, lift the button by minimap-height + gap
          so it stays visible/clickable above the map instead of being
          covered by it. */}
      <Panel
        position="bottom-right"
        style={{ marginBottom: minimapOpen ? 158 : 0 }}
      >
        <MinimapToggleButton
          open={minimapOpen}
          onToggle={() => setMinimapOpen((o) => !o)}
        />
      </Panel>
      {minimapOpen && <MiniMap pannable />}
      <FrameSelectedShortcut nodeId={selectedGraphNodeId} />
      <CanvasControls showInteractive={false} />
      <CanvasToastAnchor />
      <Background gap={20} color="var(--rf-grid)" />
    </ReactFlow></CanvasContext.Provider>
  );
}

// A pack whose install has since been removed from any online node
// won't show up in the catalog lookup — we still render the node so the
// user can see what ran, just with empty ports and a subtle "unavailable"
// hint via the inspector when they click on it.
function stubPack(name: string, version: string): CatalogPack {
  return {
    name,
    version,
    manifest_hash: "",
    node_ids: [],
    description: null,
    category: [],
    docs: null,
    source_entry: null,
    manifest_path: null,
    source_dir: null,
    inputs: {},
    outputs: {},
    params: {},
  };
}
