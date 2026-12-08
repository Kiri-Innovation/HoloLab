import type { Edge, Node } from "@xyflow/react";
import type { GraphEdge } from "../wire";
import type { ViewNodeData } from "./ViewNode";
import type { EdgeTypeCtx } from "./edgeLabels";
import { validateConnection } from "./connectionValidation";
import { algorithmNodeData, commentNodeData } from "./nodeMeta";

/** Duplicate editable draft configuration near its source. */
export function duplicateNode(source: Node<Record<string, unknown>>, id: string): Node<Record<string, unknown>> {
  const data = algorithmNodeData(source.data);
  const position = { x: source.position.x + 24, y: source.position.y + 24 };
  if (data) {
    const { runtime, previews, previewShards, nodeViewerFrames, previewRefreshToken, previewOpen, onPreviewToggle, readOnly, pinnedParams, staleness, ...copyable } = data;
    return { id, type: "algorithm", position, selected: true, data: structuredClone(copyable) };
  }
  if (commentNodeData(source.data)) {
    return {
      id,
      type: "comment",
      position,
      selected: true,
      data: { kind: "comment", comment: source.data.comment ?? null },
    };
  }
  const view = source.data as ViewNodeData;
  return { id, type: "view", position, selected: true, dragHandle: ".hl-view-drag-handle", data: { kind: "view", title: view.title ?? null, comment: view.comment ?? null } };
}

/** Copy each valid input in graph order using the same rules as a drag. */
export function duplicateInputs(
  sourceId: string,
  copyId: string,
  edges: readonly Edge[],
  context: EdgeTypeCtx,
  viewIds: ReadonlySet<string>,
  newEdgeId: () => string,
): Edge[] {
  const sourceNode = context.nodes.find(node => node.id === sourceId);
  const copiedViewIds = new Set(viewIds);
  if (viewIds.has(sourceId)) copiedViewIds.add(copyId);
  const copiedContext = {
    ...context,
    nodes: sourceNode ? [...context.nodes, { ...sourceNode, id: copyId }] : context.nodes,
    edges: [...context.edges],
  };
  const inputs: Edge[] = [];
  const connectedHandles = new Set<string>();
  for (const edge of edges) {
    if (edge.target !== sourceId || edge.source === sourceId
      || !edge.sourceHandle || !edge.targetHandle || connectedHandles.has(edge.targetHandle)) continue;
    const upstream = context.nodes.find(node => node.id === edge.source);
    const pack = upstream && context.catalogByKey.get(`${upstream.algorithm_name}@${upstream.algorithm_version}`);
    if (!pack?.outputs[edge.sourceHandle]) continue;
    const connection = {
      source: edge.source, sourceHandle: edge.sourceHandle,
      target: copyId, targetHandle: edge.targetHandle,
    };
    if (!validateConnection(connection, copiedContext, copiedViewIds).ok) continue;
    const id = newEdgeId();
    connectedHandles.add(edge.targetHandle);
    copiedContext.edges.push({ ...connection, id });
    inputs.push({ ...edge, ...connection, id, selected: false, data: structuredClone(edge.data) });
  }
  return inputs;
}

export function hydrateDraftEdge(edge: GraphEdge): Edge {
  const { id, source, sourceHandle, target, targetHandle, source_label, target_label, ...extensions } = edge;
  return { id, source, sourceHandle, target, targetHandle, type: "typed", data: { extensions } };
}

export function serializeDraftEdge(edge: Edge): GraphEdge {
  return {
    ...(edge.data?.extensions as Record<string, unknown> | undefined),
    id: edge.id,
    source: edge.source,
    sourceHandle: edge.sourceHandle ?? "",
    target: edge.target,
    targetHandle: edge.targetHandle ?? "",
  };
}
