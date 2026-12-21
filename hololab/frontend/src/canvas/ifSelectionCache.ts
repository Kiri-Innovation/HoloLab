import type { Edge, Node } from "@xyflow/react";
import type {
  CachedIfSelection,
  ConditionalDecision,
  ConditionalRouting,
  VariableDeclarations,
} from "../wire";
import type { AlgorithmNodeData } from "./AlgorithmNode";
import { isIfNodeData } from "./conditional";
import { isPortalInNodeData, isPortalOutNodeData, portalSourceIdFromParams } from "./portals";

type NodeLike = Pick<Node<any>, "id" | "type" | "data">;
type EdgeLike = Pick<Edge<any>, "id" | "source" | "sourceHandle" | "target" | "targetHandle">;

function sameTypedScalar(a: unknown, b: unknown): boolean {
  if (typeof a !== typeof b) return false;
  if (Object.is(a, b)) return true;
  if (a != null && b != null && typeof a === "object") {
    return JSON.stringify(a) === JSON.stringify(b);
  }
  return false;
}

function resolveEffectiveVar(
  name: string,
  variables: VariableDeclarations,
  caseValues: Record<string, unknown>,
): { present: boolean; value: unknown } {
  if (Object.hasOwn(caseValues, name)) {
    return { present: true, value: caseValues[name] };
  }
  const decl = variables[name];
  if (decl && decl.default !== undefined) {
    return { present: true, value: decl.default };
  }
  return { present: false, value: undefined };
}

/** Resolve the effective raw condition string for an IF node without AST execution. */
export function resolveIfConditionExpr(
  data: AlgorithmNodeData,
  variables: VariableDeclarations,
  caseValues: Record<string, unknown>,
): { ok: true; expr: string; boundVar: string | null } | { ok: false; expr: string; boundVar: string | null } {
  const boundVar = data.param_bindings?.condition ?? null;
  if (boundVar) {
    const decl = variables[boundVar];
    if (!decl || (decl.type !== "code" && decl.type !== "string")) {
      return { ok: false, expr: "", boundVar };
    }
    const resolved = resolveEffectiveVar(boundVar, variables, caseValues);
    if (!resolved.present || typeof resolved.value !== "string") {
      return { ok: false, expr: "", boundVar };
    }
    return { ok: true, expr: resolved.value, boundVar };
  }
  const raw = data.params?.condition;
  if (raw == null) return { ok: true, expr: "", boundVar: null };
  if (typeof raw !== "string") return { ok: false, expr: "", boundVar: null };
  return { ok: true, expr: raw, boundVar: null };
}

/**
 * Pure client-side freshness check mirroring backend ``compute_if_input_signature``.
 * Returns true iff the persisted selection's condition expression and every
 * referenced variable's exact typed effective value still match the live state.
 */
export function matchesCachedIfSelection(
  entry: CachedIfSelection | undefined,
  data: AlgorithmNodeData,
  variables: VariableDeclarations,
  caseValues: Record<string, unknown>,
): boolean {
  if (!entry || !entry.decision) return false;
  const resolvedCond = resolveIfConditionExpr(data, variables, caseValues);
  if (!resolvedCond.ok) return false;
  if (entry.condition_expr !== resolvedCond.expr) return false;
  if (entry.decision.condition !== resolvedCond.expr) return false;

  const refVars = new Set<string>(entry.decision.referenced_variables ?? []);
  if (resolvedCond.boundVar) refVars.add(resolvedCond.boundVar);
  const cachedValues = entry.decision.referenced_values ?? {};

  for (const name of refVars) {
    const cur = resolveEffectiveVar(name, variables, caseValues);
    const hadCached = Object.hasOwn(cachedValues, name);
    if (cur.present !== hadCached) return false;
    if (cur.present && !sameTypedScalar(cur.value, cachedValues[name])) {
      return false;
    }
  }
  return true;
}

function resolveLiveSource(
  startId: string,
  decisions: Record<string, ConditionalDecision>,
  nodeById: ReadonlyMap<string, NodeLike>,
  edges: readonly EdgeLike[],
): { node_id: string; port: string } | null {
  let curId = startId;
  let curPort = "out";
  const visited = new Set<string>();

  while (true) {
    const node = nodeById.get(curId);
    if (!node) return null;
    const nd = node.data as AlgorithmNodeData | undefined;
    if (isPortalOutNodeData(nd)) {
      if (curPort !== "out" || visited.has(curId)) return null;
      visited.add(curId);
      const pid = portalSourceIdFromParams(nd?.params);
      if (!pid) return null;
      const pin = nodeById.get(pid);
      if (!pin || !isPortalInNodeData(pin.data as AlgorithmNodeData | undefined)) return null;
      curId = pid;
      curPort = "in";
      continue;
    }
    if (isPortalInNodeData(nd)) {
      if (visited.has(curId)) return null;
      visited.add(curId);
      const matching = edges.filter(
        (e) => e.target === curId && (e.targetHandle ?? "") === "in",
      );
      if (matching.length !== 1) return null;
      curId = matching[0].source;
      curPort = matching[0].sourceHandle ?? "";
      continue;
    }
    if (!isIfNodeData(nd)) {
      return { node_id: curId, port: curPort };
    }
    if (curPort !== "out" || visited.has(curId)) return null;
    visited.add(curId);
    const decision = decisions[curId];
    if (!decision || decision.status !== "resolved" || !decision.selected_port) {
      return null;
    }
    const matching = edges.filter(
      (e) => e.target === curId && (e.targetHandle ?? "") === decision.selected_port,
    );
    if (matching.length !== 1) return null;
    curId = matching[0].source;
    curPort = matching[0].sourceHandle ?? "";
  }
}

/**
 * Synchronously project ``ConditionalRouting`` from the current Case's persisted
 * IF selection cache so opening the canvas or switching Cases restores matching
 * choices on frame 0 without waiting for ``/analyze`` or flashing "待求值".
 *
 * Always recomputes ``resolved_source`` from live edges so rewiring never cites
 * a stale upstream producer.
 */
export function deriveRoutingFromCache({
  nodes,
  edges,
  variables,
  caseValues,
  caseCache,
}: {
  nodes: readonly NodeLike[];
  edges: readonly EdgeLike[];
  variables: VariableDeclarations;
  caseValues: Record<string, unknown>;
  caseCache: Readonly<Record<string, CachedIfSelection>> | undefined;
}): ConditionalRouting | null {
  const execNodes = new Map<string, NodeLike>();
  let hasIf = false;
  for (const node of nodes) {
    if (node.type === "view" || node.type === "comment") continue;
    execNodes.set(node.id, node);
    if (isIfNodeData(node.data as AlgorithmNodeData | undefined)) {
      hasIf = true;
    }
  }
  if (!hasIf) return null;

  const incoming = new Map<string, EdgeLike[]>();
  const outgoing = new Map<string, EdgeLike[]>();
  const portalInForOut = new Map<string, string>();
  for (const edge of edges) {
    if (execNodes.has(edge.source) && execNodes.has(edge.target)) {
      const inc = incoming.get(edge.target) ?? [];
      inc.push(edge);
      incoming.set(edge.target, inc);
      const out = outgoing.get(edge.source) ?? [];
      out.push(edge);
      outgoing.set(edge.source, out);
    }
  }
  for (const [id, node] of execNodes.entries()) {
    const data = node.data as AlgorithmNodeData | undefined;
    if (!isPortalOutNodeData(data)) continue;
    const pid = portalSourceIdFromParams(data?.params);
    if (!pid) continue;
    const pin = execNodes.get(pid);
    if (!pin || !isPortalInNodeData(pin.data as AlgorithmNodeData | undefined)) continue;
    portalInForOut.set(id, pid);
    const out = outgoing.get(pid) ?? [];
    out.push({ id: `__portal__:${pid}->${id}`, source: pid, target: id });
    outgoing.set(pid, out);
  }

  const decisions: Record<string, ConditionalDecision> = {};
  const activeNodes = new Set<string>();
  const inactiveEdges = new Set<string>();

  const sinks: string[] = [];
  for (const id of execNodes.keys()) {
    if ((outgoing.get(id)?.length ?? 0) === 0) sinks.push(id);
  }

  const queue: string[] = [...sinks];
  while (queue.length > 0) {
    const nid = queue.shift()!;
    if (activeNodes.has(nid)) continue;
    activeNodes.add(nid);
    const node = execNodes.get(nid)!;
    const data = node.data as AlgorithmNodeData;
    if (isIfNodeData(data)) {
      const entry = caseCache?.[nid];
      let decision: ConditionalDecision;
      if (entry && matchesCachedIfSelection(entry, data, variables, caseValues)) {
        decision = {
          ...entry.decision,
          resolved_source: null,
          cache_state: "fresh",
        };
      } else {
        const cond = resolveIfConditionExpr(data, variables, caseValues);
        decision = {
          node_id: nid,
          condition: cond.expr,
          status: "pending",
          result: null,
          selected_port: null,
          unselected_port: null,
          referenced_variables: [],
          referenced_values: {},
          resolved_source: null,
          error: null,
          cache_state: entry ? "stale" : "uncached",
        };
      }
      decisions[nid] = decision;
      const inEdges = incoming.get(nid) ?? [];
      if (decision.status === "resolved" && decision.selected_port) {
        for (const edge of inEdges) {
          if ((edge.targetHandle ?? "") === decision.selected_port) {
            if (!activeNodes.has(edge.source)) queue.push(edge.source);
          } else {
            inactiveEdges.add(edge.id);
          }
        }
      } else if (decision.status === "pending") {
        // Pending/stale IF keeps both branches visible and non-blocking until refreshed or run on demand.
        for (const edge of inEdges) {
          if (!activeNodes.has(edge.source)) queue.push(edge.source);
        }
      } else {
        for (const edge of inEdges) {
          inactiveEdges.add(edge.id);
        }
      }
    } else {
      const pid = portalInForOut.get(nid);
      if (pid && !activeNodes.has(pid)) queue.push(pid);
      for (const edge of incoming.get(nid) ?? []) {
        if (!activeNodes.has(edge.source)) queue.push(edge.source);
      }
    }
  }

  const inactiveNodes: string[] = [];
  for (const [id, node] of execNodes.entries()) {
    if (!activeNodes.has(id)) {
      inactiveNodes.push(id);
      const data = node.data as AlgorithmNodeData;
      // Also project cached decision for any nested IF sitting inside an
      // inactive outer branch so manual runs of nodes in that branch check
      // ONLY the inner IF's selected upstream and ↻ refresh works cleanly.
      if (isIfNodeData(data) && !decisions[id]) {
        const entry = caseCache?.[id];
        if (entry && matchesCachedIfSelection(entry, data, variables, caseValues)) {
          decisions[id] = {
            ...entry.decision,
            resolved_source: null,
            cache_state: "fresh",
          };
        } else {
          const cond = resolveIfConditionExpr(data, variables, caseValues);
          decisions[id] = {
            node_id: id,
            condition: cond.expr,
            status: "pending",
            result: null,
            selected_port: null,
            unselected_port: null,
            referenced_variables: [],
            referenced_values: {},
            resolved_source: null,
            error: null,
            cache_state: entry ? "stale" : "uncached",
          };
        }
      }
    }
  }
  const inactiveSet = new Set(inactiveNodes);
  for (const edge of edges) {
    if (inactiveSet.has(edge.target)) inactiveEdges.add(edge.id);
  }

  // Always compute resolved_source from LIVE edges (never stale cached wire).
  for (const [nid, decision] of Object.entries(decisions)) {
    if (decision.status === "resolved") {
      decisions[nid] = {
        ...decision,
        resolved_source: resolveLiveSource(nid, decisions, execNodes, edges),
      };
    }
  }

  return {
    decisions,
    active_nodes: [...activeNodes].sort(),
    inactive_nodes: inactiveNodes.sort(),
    inactive_edges: [...inactiveEdges].sort(),
  };
}
