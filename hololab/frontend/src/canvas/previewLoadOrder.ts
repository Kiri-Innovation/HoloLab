import { createContext, useContext } from "react";

/** Explicit user-initiated or standalone preview fetches always preempt
 *  background canvas hydration. */
export const PREVIEW_USER_PRIORITY = -1;

/** Fallback priority for handles whose owning node is absent from the active
 *  graph (never starves, just runs after known graph nodes). */
export const PREVIEW_UNKNOWN_PRIORITY = Number.MAX_SAFE_INTEGER;

export interface PreviewOrderNode {
  id: string;
  kind?: string;
  position?: { x?: number; y?: number } | null;
  previewOpen?: boolean;
}

export interface PreviewOrderEdge {
  source: string;
  target: string;
}

export interface PreviewNodeOrder {
  /** Deterministic downstream-to-upstream order of every node id in the graph. */
  orderedNodeIds: string[];
  /** Dense 0-based load rank (0 = highest priority / most downstream). */
  rankByNodeId: Map<string, number>;
  /** Longest directed path length to a downstream sink (0 = terminal leaf). */
  depthByNodeId: Map<string, number>;
}

/**
 * Compute a deterministic downstream-to-upstream preview load order for a
 * workflow graph.
 *
 * Ordering guarantees:
 *  1. Topological depth from downstream sinks (``depth`` ascending):
 *     terminal leaves have ``depth = 0``, parents of leaves have ``depth = 1``,
 *     and earliest initial inputs have the largest depth. Using the longest
 *     path to any sink ensures an early input with a short side-branch never
 *     jumps ahead of intermediate stages on its deeper branch.
 *  2. Non-executing ``view`` stickers are transparent observers: edges into a
 *     ``view`` node never demote the producing algorithm node from being a
 *     leaf, and mark that producer as having a visible preview.
 *  3. Cycles & malformed edges (self-loops, duplicate edges, dangling node
 *     ids) never deadlock or drop nodes. Cycles with an exit path to an
 *     acyclic sink inherit bounded reverse-BFS distance from that exit; pure
 *     closed cycles receive ``maxAcyclicDepth + 1`` so healthy terminal
 *     outputs load first while cyclic nodes still load deterministically.
 *  4. Within the same topological depth (multi-branch tie-breaking):
 *     connected pipeline sinks precede unwired isolated nodes; nodes with
 *     open preview drawers (or attached view stickers) precede collapsed
 *     nodes; then rightmost ``position.x`` descending, topmost ``position.y``
 *     ascending, and ``id`` lexicographically ascending.
 */
export function computePreviewNodeOrder(
  nodes: readonly PreviewOrderNode[],
  edges: readonly PreviewOrderEdge[],
): PreviewNodeOrder {
  const nodeById = new Map<string, PreviewOrderNode>();
  for (const node of nodes) {
    if (!node || typeof node.id !== "string" || !node.id || node.kind === "comment" || nodeById.has(node.id)) {
      continue;
    }
    nodeById.set(node.id, node);
  }

  const viewNodeIds = new Set<string>();
  const execIds: string[] = [];
  for (const [id, node] of nodeById) {
    if (node.kind === "view") {
      viewNodeIds.add(id);
    } else {
      execIds.push(id);
    }
  }

  const outAdj = new Map<string, Set<string>>();
  const inAdj = new Map<string, Set<string>>();
  for (const id of execIds) {
    outAdj.set(id, new Set());
    inAdj.set(id, new Set());
  }

  const hasAttachedView = new Set<string>();
  for (const edge of edges) {
    if (!edge || typeof edge.source !== "string" || typeof edge.target !== "string") {
      continue;
    }
    const { source, target } = edge;
    if (source === target) continue;
    if (!nodeById.has(source) || !nodeById.has(target)) continue;
    if (viewNodeIds.has(source)) continue;
    if (viewNodeIds.has(target)) {
      hasAttachedView.add(source);
      continue;
    }
    outAdj.get(source)!.add(target);
    inAdj.get(target)!.add(source);
  }

  // Reverse Kahn's algorithm: longest directed path to any sink.
  const depthByNodeId = new Map<string, number>();
  const remainingOut = new Map<string, number>();
  const queue: string[] = [];
  for (const id of execIds) {
    const deg = outAdj.get(id)!.size;
    remainingOut.set(id, deg);
    if (deg === 0) {
      depthByNodeId.set(id, 0);
      queue.push(id);
    }
  }

  let head = 0;
  let maxAcyclicDepth = -1;
  while (head < queue.length) {
    const u = queue[head++];
    const du = depthByNodeId.get(u)!;
    if (du > maxAcyclicDepth) maxAcyclicDepth = du;
    for (const parent of inAdj.get(u)!) {
      const nextDepth = du + 1;
      const prevDepth = depthByNodeId.get(parent);
      if (prevDepth === undefined || nextDepth > prevDepth) {
        depthByNodeId.set(parent, nextDepth);
      }
      const rem = remainingOut.get(parent)! - 1;
      remainingOut.set(parent, rem);
      if (rem === 0) {
        queue.push(parent);
      }
    }
  }

  // Resolve any nodes trapped in or upstream of a cycle safely & finitely.
  const unresolved = execIds.filter((id) => (remainingOut.get(id) ?? 0) > 0);
  if (unresolved.length > 0) {
    // Seed reverse BFS from any cycle node that already has an exit path to
    // a resolved acyclic node (its provisional depth was set during Kahn).
    const bfsQueue: string[] = [];
    const bfsVisited = new Set<string>();
    for (const id of unresolved) {
      if (depthByNodeId.has(id)) {
        bfsQueue.push(id);
        bfsVisited.add(id);
      }
    }
    let bHead = 0;
    while (bHead < bfsQueue.length) {
      const u = bfsQueue[bHead++];
      const du = depthByNodeId.get(u)!;
      for (const parent of inAdj.get(u)!) {
        if ((remainingOut.get(parent) ?? 0) <= 0) continue;
        if (!bfsVisited.has(parent)) {
          bfsVisited.add(parent);
          const candidate = du + 1;
          const prev = depthByNodeId.get(parent);
          depthByNodeId.set(parent, prev === undefined ? candidate : Math.max(prev, candidate));
          bfsQueue.push(parent);
        }
      }
    }
    let maxResolved = maxAcyclicDepth;
    for (const d of depthByNodeId.values()) {
      if (d > maxResolved) maxResolved = d;
    }
    const pureCycleDepth = maxResolved + 1;
    for (const id of unresolved) {
      if (!depthByNodeId.has(id)) {
        depthByNodeId.set(id, pureCycleDepth);
      }
    }
  }

  for (const id of viewNodeIds) {
    depthByNodeId.set(id, 0);
  }

  const xOf = (node: PreviewOrderNode) => {
    const x = node.position?.x;
    return typeof x === "number" && Number.isFinite(x) ? x : Number.NEGATIVE_INFINITY;
  };
  const yOf = (node: PreviewOrderNode) => {
    const y = node.position?.y;
    return typeof y === "number" && Number.isFinite(y) ? y : Number.POSITIVE_INFINITY;
  };
  const isIsolated = (id: string) => {
    if (viewNodeIds.has(id)) return false;
    return (
      (inAdj.get(id)?.size ?? 0) === 0 &&
      (outAdj.get(id)?.size ?? 0) === 0 &&
      !hasAttachedView.has(id)
    );
  };
  const isPreviewVisible = (id: string) => {
    if (viewNodeIds.has(id)) return true;
    const node = nodeById.get(id);
    return Boolean(node?.previewOpen) || hasAttachedView.has(id);
  };

  const orderedNodeIds = [...nodeById.keys()].sort((a, b) => {
    const da = depthByNodeId.get(a) ?? Number.MAX_SAFE_INTEGER;
    const db = depthByNodeId.get(b) ?? Number.MAX_SAFE_INTEGER;
    if (da !== db) return da - db;

    const isoA = isIsolated(a) ? 1 : 0;
    const isoB = isIsolated(b) ? 1 : 0;
    if (isoA !== isoB) return isoA - isoB;

    const visA = isPreviewVisible(a) ? 0 : 1;
    const visB = isPreviewVisible(b) ? 0 : 1;
    if (visA !== visB) return visA - visB;

    const xa = xOf(nodeById.get(a)!);
    const xb = xOf(nodeById.get(b)!);
    if (xa !== xb) return xb - xa;

    const ya = yOf(nodeById.get(a)!);
    const yb = yOf(nodeById.get(b)!);
    if (ya !== yb) return ya - yb;

    return a < b ? -1 : a > b ? 1 : 0;
  });

  const rankByNodeId = new Map<string, number>();
  orderedNodeIds.forEach((id, idx) => rankByNodeId.set(id, idx));

  return { orderedNodeIds, rankByNodeId, depthByNodeId };
}

export interface PreviewWorkLike {
  graphNodeId: string;
  elementId?: string;
}

/** Numeric queue priority for a preview work item (lower = more urgent). */
export function previewWorkPriority(
  item: PreviewWorkLike,
  order: PreviewNodeOrder,
): number {
  const rank = order.rankByNodeId.get(item.graphNodeId);
  if (rank === undefined) return PREVIEW_UNKNOWN_PRIORITY;
  return rank * 2 + (item.elementId != null ? 1 : 0);
}

/** Return a new array sorted downstream-to-upstream while preserving relative
 *  order for items with identical priority. */
export function sortPreviewWork<T extends PreviewWorkLike>(
  items: readonly T[],
  order: PreviewNodeOrder,
): T[] {
  return items
    .map((item, idx) => ({ item, idx, prio: previewWorkPriority(item, order) }))
    .sort((a, b) => (a.prio !== b.prio ? a.prio - b.prio : a.idx - b.idx))
    .map((entry) => entry.item);
}

// ---------------------------------------------------------------------------
// Active canvas handle-priority registry
// ---------------------------------------------------------------------------
// Lets shared metadata/summary queues in ``api.ts`` prioritize downstream
// handles automatically and dynamically re-score queued requests when edges
// or nodes change mid-load without prop-drilling through every preview.

const _handlePriorities = new Map<string, number>();
const _reprioritizeListeners = new Set<() => void>();

export function setActiveHandlePriorities(
  entries: Iterable<[string, number]>,
): void {
  _handlePriorities.clear();
  for (const [handleId, priority] of entries) {
    const prev = _handlePriorities.get(handleId);
    if (prev === undefined || priority < prev) {
      _handlePriorities.set(handleId, priority);
    }
  }
  for (const listener of _reprioritizeListeners) {
    listener();
  }
}

export function clearActiveHandlePriorities(): void {
  if (_handlePriorities.size === 0) return;
  _handlePriorities.clear();
  for (const listener of _reprioritizeListeners) {
    listener();
  }
}

export function getActiveHandlePriority(
  handleId: string,
  fallback = PREVIEW_USER_PRIORITY,
): number {
  const prio = _handlePriorities.get(handleId);
  return prio === undefined ? fallback : prio;
}

export function subscribeHandlePriorityChanges(listener: () => void): () => void {
  _reprioritizeListeners.add(listener);
  return () => _reprioritizeListeners.delete(listener);
}

// ---------------------------------------------------------------------------
// Per-node preview priority context (consumed by LazyThumb / DeferredProxyImage)
// ---------------------------------------------------------------------------

export const PreviewLoadPriorityContext = createContext<number | undefined>(
  undefined,
);

export function usePreviewLoadPriority(): number {
  const rank = useContext(PreviewLoadPriorityContext);
  return rank === undefined ? PREVIEW_USER_PRIORITY : rank;
}
