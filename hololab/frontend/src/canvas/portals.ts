import type { Edge, Node } from "@xyflow/react";
import type { CatalogPack, GraphEdge, GraphNode } from "../wire";

export const PORTAL_IN_NAME = "@builtin/portal-in";
export const PORTAL_OUT_NAME = "@builtin/portal-out";
export const PORTAL_IN_DISPLAY_NAME = "portal-in";
export const PORTAL_OUT_DISPLAY_NAME = "portal-out";
export const PORTAL_ID_PARAM = "portal_id";
export const MAX_PORTAL_NODE_ID_LENGTH = 128;

export function isPortalInName(name?: string | null): boolean {
  return name === PORTAL_IN_NAME;
}

export function isPortalOutName(name?: string | null): boolean {
  return name === PORTAL_OUT_NAME;
}

export function isPortalName(name?: string | null): boolean {
  return isPortalInName(name) || isPortalOutName(name);
}

export function isPortalInGraphNode(
  node: Pick<GraphNode, "kind" | "operation" | "algorithm_name">,
): boolean {
  return (
    (node.kind === "intrinsic" && node.operation === "portal-in") ||
    node.algorithm_name === PORTAL_IN_NAME
  );
}

export function isPortalOutGraphNode(
  node: Pick<GraphNode, "kind" | "operation" | "algorithm_name">,
): boolean {
  return (
    (node.kind === "intrinsic" && node.operation === "portal-out") ||
    node.algorithm_name === PORTAL_OUT_NAME
  );
}

export function isPortalGraphNode(
  node: Pick<GraphNode, "kind" | "operation" | "algorithm_name">,
): boolean {
  return isPortalInGraphNode(node) || isPortalOutGraphNode(node);
}

type PortalDataLike = {
  pack?: { name?: string | null };
  kind?: string;
  operation?: string;
  params?: Record<string, unknown>;
} | null | undefined;

export function isPortalInNodeData(data: PortalDataLike): boolean {
  if (!data) return false;
  return (
    isPortalInName(data.pack?.name) ||
    (data.kind === "intrinsic" && data.operation === "portal-in")
  );
}

export function isPortalOutNodeData(data: PortalDataLike): boolean {
  if (!data) return false;
  return (
    isPortalOutName(data.pack?.name) ||
    (data.kind === "intrinsic" && data.operation === "portal-out")
  );
}

export function isPortalNodeData(data: PortalDataLike): boolean {
  return isPortalInNodeData(data) || isPortalOutNodeData(data);
}

export function portalFields(name: string) {
  if (isPortalInName(name)) {
    return { kind: "intrinsic" as const, operation: "portal-in" as const };
  }
  if (isPortalOutName(name)) {
    return { kind: "intrinsic" as const, operation: "portal-out" as const };
  }
  return {};
}

export function portalInPresentation(): CatalogPack {
  return {
    name: PORTAL_IN_NAME,
    version: "1",
    manifest_hash: "portal-in-v1",
    node_ids: [],
    category: ["system"],
    description: "连线传送门入口：接收一个输出端口并供远处的多个独立传送门出口引用，无跨画布长线。",
    docs: "纯透传连线节点：不派发 Job、不复制产物、不要求执行环境；节点自身 ID 可编辑，修改时原子同步当前草稿引用。",
    source_entry: null,
    inputs: {
      in: {
        tags: ["any"],
        storage: "dir",
        description: "接入要传送的上游输出",
        required: false,
      },
    },
    outputs: {},
    params: {},
  };
}

export function portalOutPresentation(): CatalogPack {
  return {
    name: PORTAL_OUT_NAME,
    version: "1",
    manifest_hash: "portal-out-v1",
    node_ids: [],
    category: ["system"],
    description: "连线传送门出口：按真实节点 ID 引用一个传送门入口并原样透传产物、类型与轴信息。",
    docs: "每个出口独立放置、移动、选入口或删除，互不影响；语义等价直连，不产生额外任务或产物复制。",
    source_entry: null,
    inputs: {},
    outputs: {
      out: {
        tags: ["any"],
        storage: "dir",
        description: "透传所引用传送门入口的上游输出",
        preview: null,
      },
    },
    params: {
      [PORTAL_ID_PARAM]: {
        type: "string",
        default: "",
        description: "引用的传送门入口真实节点 ID",
        optional: true,
      },
    },
  };
}

export function portalSourceIdFromParams(params?: Record<string, unknown> | null): string | null {
  const raw = params?.[PORTAL_ID_PARAM];
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  return trimmed.length > 0 ? trimmed : null;
}

export function portalSourceIdFromNode(
  node: Pick<GraphNode, "kind" | "operation" | "algorithm_name" | "params"> | null | undefined,
): string | null {
  if (!node || !isPortalOutGraphNode(node)) return null;
  return portalSourceIdFromParams(node.params);
}

export function validatePortalNodeId(
  newId: string,
  oldId: string,
  existingIds: ReadonlySet<string>,
): string | null {
  if (!newId) return "节点 ID 不能为空";
  if (newId !== newId.trim() || /\s/.test(newId)) return "节点 ID 不能包含空格或空白字符";
  if (newId.includes("/")) return "节点 ID 不能包含 '/'";
  if (newId.length > MAX_PORTAL_NODE_ID_LENGTH) {
    return `节点 ID 过长（上限 ${MAX_PORTAL_NODE_ID_LENGTH} 字符）`;
  }
  if (newId !== oldId && existingIds.has(newId)) {
    return `节点 ID「${newId}」已存在，请换一个名称`;
  }
  return null;
}

export function suggestPortalInId(existingIds: ReadonlySet<string>, prefix = "portal"): string {
  for (let i = 1; i < 10_000; i += 1) {
    const candidate = `${prefix}_${i}`;
    if (!existingIds.has(candidate)) return candidate;
  }
  return `${prefix}_${Date.now()}`;
}

export function suggestPortalOutId(existingIds: ReadonlySet<string>, portalInId?: string): string {
  const base = portalInId ? `${portalInId}_out` : "portal_out";
  for (let i = 1; i < 10_000; i += 1) {
    const candidate = `${base}_${i}`;
    if (!existingIds.has(candidate)) return candidate;
  }
  return `${base}_${Date.now()}`;
}

export function referencingPortalOutputs<T extends Pick<Node<any>, "id" | "data">>(
  nodes: readonly T[],
  portalInId: string,
  excludeIds: ReadonlySet<string> = new Set(),
): T[] {
  return nodes.filter((node) => {
    if (excludeIds.has(node.id)) return false;
    const data = node.data as PortalDataLike;
    if (!isPortalOutNodeData(data)) return false;
    return portalSourceIdFromParams(data?.params) === portalInId;
  });
}

/**
 * Atomically rename a ``portal-in`` node's real ID in ReactFlow state, updating
 * the node's ``id``, all incident edges, and every ``portal-out`` referencing it.
 */
export function renamePortalInCanvasState<
  N extends Node<Record<string, unknown>>,
  E extends Edge,
>(
  nodes: readonly N[],
  edges: readonly E[],
  oldId: string,
  newId: string,
): { ok: true; nodes: N[]; edges: E[] } | { ok: false; error: string } {
  const existingIds = new Set(nodes.map((n) => n.id));
  const target = nodes.find((n) => n.id === oldId);
  if (!target) return { ok: false, error: `节点「${oldId}」不存在` };
  if (!isPortalInNodeData(target.data as PortalDataLike)) {
    return { ok: false, error: `节点「${oldId}」不是传送门入口` };
  }
  const err = validatePortalNodeId(newId, oldId, existingIds);
  if (err) return { ok: false, error: err };
  if (newId === oldId) return { ok: true, nodes: [...nodes], edges: [...edges] };

  const nextNodes = nodes.map((node) => {
    if (node.id === oldId) {
      return { ...node, id: newId };
    }
    const data = node.data as PortalDataLike;
    if (isPortalOutNodeData(data) && portalSourceIdFromParams(data?.params) === oldId) {
      return {
        ...node,
        data: {
          ...node.data,
          params: { ...(data?.params ?? {}), [PORTAL_ID_PARAM]: newId },
        },
      };
    }
    return node;
  });
  const nextEdges = edges.map((edge) => {
    if (edge.source !== oldId && edge.target !== oldId) return edge;
    return {
      ...edge,
      source: edge.source === oldId ? newId : edge.source,
      target: edge.target === oldId ? newId : edge.target,
    };
  });
  return { ok: true, nodes: nextNodes, edges: nextEdges };
}

/** Implicit ``portal-in -> portal-out`` links for graph traversal and cycle detection. */
export function portalVirtualLinksFromGraph(
  nodes: readonly Pick<GraphNode, "id" | "kind" | "operation" | "algorithm_name" | "params">[],
): Array<{ source: string; target: string }> {
  const portalInIds = new Set(nodes.filter(isPortalInGraphNode).map((n) => n.id));
  const links: Array<{ source: string; target: string }> = [];
  for (const node of nodes) {
    if (!isPortalOutGraphNode(node)) continue;
    const srcId = portalSourceIdFromParams(node.params);
    if (srcId && portalInIds.has(srcId)) {
      links.push({ source: srcId, target: node.id });
    }
  }
  return links;
}

/** Follow a wire backwards through any chain of portals, stopping at the first non-portal node. */
export function resolveThroughPortals(
  nodes: readonly Pick<GraphNode, "id" | "kind" | "operation" | "algorithm_name" | "params">[],
  edges: readonly Pick<GraphEdge, "source" | "sourceHandle" | "target" | "targetHandle">[],
  sourceId: string,
  sourceHandle: string,
): { nodeId: string; port: string } | null {
  const byId = new Map(nodes.map((n) => [n.id, n]));
  let curId = sourceId;
  let curPort = sourceHandle;
  const visited = new Set<string>();
  while (true) {
    const node = byId.get(curId);
    if (!node) return null;
    if (isPortalOutGraphNode(node)) {
      if (curPort !== "out" || visited.has(curId)) return null;
      visited.add(curId);
      const pid = portalSourceIdFromParams(node.params);
      if (!pid) return null;
      const pin = byId.get(pid);
      if (!pin || !isPortalInGraphNode(pin)) return null;
      curId = pid;
      curPort = "in";
      continue;
    }
    if (isPortalInGraphNode(node)) {
      if (visited.has(curId)) return null;
      visited.add(curId);
      const incoming = edges.filter((e) => e.target === curId && e.targetHandle === "in");
      if (incoming.length !== 1) return null;
      curId = incoming[0].source;
      curPort = incoming[0].sourceHandle;
      continue;
    }
    return { nodeId: curId, port: curPort };
  }
}

/** Check whether adding an edge ``sourceId -> targetId`` would introduce a cycle (including portal links). */
export function wouldCreateGraphCycle(
  nodes: readonly Pick<GraphNode, "id" | "kind" | "operation" | "algorithm_name" | "params">[],
  edges: readonly Pick<GraphEdge, "source" | "target">[],
  sourceId: string,
  targetId: string,
): boolean {
  if (sourceId === targetId) return true;
  const outgoing = new Map<string, string[]>();
  const add = (from: string, to: string) => {
    const list = outgoing.get(from);
    if (list) list.push(to);
    else outgoing.set(from, [to]);
  };
  for (const e of edges) add(e.source, e.target);
  for (const link of portalVirtualLinksFromGraph(nodes)) add(link.source, link.target);
  // Adding sourceId -> targetId creates a cycle iff sourceId is reachable from targetId.
  const visited = new Set<string>();
  const stack = [targetId];
  while (stack.length > 0) {
    const cur = stack.pop()!;
    if (cur === sourceId) return true;
    if (visited.has(cur)) continue;
    visited.add(cur);
    for (const next of outgoing.get(cur) ?? []) {
      if (!visited.has(next)) stack.push(next);
    }
  }
  return false;
}

/** Normalized semantic incoming key for ``staleness.ts`` and ``diffGraphs.ts``. */
export function semanticIncomingEdgeKey(
  nodes: readonly GraphNode[],
  edges: readonly GraphEdge[],
  edge: GraphEdge,
): string {
  const src = nodes.find((n) => n.id === edge.source);
  if (src && isPortalGraphNode(src)) {
    const resolved = resolveThroughPortals(nodes, edges, edge.source, edge.sourceHandle);
    if (resolved) return `${resolved.nodeId}\0${resolved.port}\0${edge.targetHandle}`;
    return `__unresolved_portal__:${edge.source}\0${edge.sourceHandle}\0${edge.targetHandle}`;
  }
  return `${edge.source}\0${edge.sourceHandle}\0${edge.targetHandle}`;
}
