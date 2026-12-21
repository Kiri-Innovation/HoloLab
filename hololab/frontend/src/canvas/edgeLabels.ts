// Compute the human-readable "data type" carried by an edge.
//
// Mirrors the backend's ``effective_output_tags`` walk in
// hololab/gateway/workflows.py: generic utility packs (``arrayfy`` /
// ``get-index``) declare an output with ``tags_from: <input_name>`` so the
// element type propagates from whatever the caller wired in. A frontend
// edge label wants the *displayed* type, not the raw declaration, so we
// follow the same chain — a bare walk of the graph's edges + catalog is
// enough because the DAG is small (dozens of nodes) and cycles collapse
// to ``any`` via the visited set.
//
// The result is the same shape ``AlgorithmNode``'s port dot + node badge
// already use: a tag list plus the effective ``arrayed`` flag PLUS the
// dim-label list (outer→inner). Callers format both into a chip string
// via ``formatTypeLabel``.
//
// Chip display rules (see design contract):
//   * ``T``                          — scalar, no counts
//   * ``T(N)``                       — scalar with tag-specific inner count
//   * ``T[N]``                       — 1-D arrayed, unlabeled
//   * ``T[label:N]``                 — 1-D arrayed, dim label present
//   * ``T[?]``                       — 1-D arrayed, count unknown (no handle yet)
//   * ``T[C][F]``                    — 2-D arrayed, unlabeled (inner→outer)
//   * ``T[inner_label:C][outer_label:F]`` — 2-D labeled (inner→outer)
//   * ``T(N)[label:N]``              — internal count + labeled array size
//
// Dimension order: backend data is outer-first (dimLabels[0] = outermost).
// The chip renders inner-first (Python-convention: T[cam:21][frame:100])
// so that the "element type" bracket sits closest to the tag name.

import { runtimeFromSummary, typeFromLegacy } from "../types/legacyPortType";
import { renderPortType } from "../types/renderPortType";
import type { CatalogPack, GraphEdge, GraphNode } from "../wire";

import { isAlgorithmGraphNode } from "./nodeMeta";
import { logicalArrayOutput } from "./logicalArrayConnections";
import { isPortalGraphNode, resolveThroughPortals } from "./portals";

export interface EdgeType {
  runtimeShape?: import("../types/portTypeIR").RuntimeShape;
  tags: string[];
  arrayed: boolean;
  /** Per-dimension labels, outer-first (mirrors backend storage order).
   *  Length = arrayed depth. An unlabeled dim is the empty string ``""``.
   *  Empty when scalar.  formatTypeLabel renders these inner→outer. */
  dimLabels: string[];
}

// Walk ``tags_from`` back to the ultimate producer. Independent from
// the dim-labels walk (own visited set) — mirrors the backend's
// ``effective_output_tags`` in workflows.py. Merging the two walks into
// one visited set (as the earlier combined resolver did) polluted the
// tag walk with hops the dim walk had already taken, so a ``get-index``
// whose ``tags_from`` and ``dim_labels_from_input`` both point at
// ``arr`` fell through the cycle guard and rendered ``any`` even though
// the upstream was a concrete ``image``.
function walkTags(
  nodeId: string,
  portName: string,
  ctx: EdgeTypeCtx,
  visited: Set<string>,
): string[] {
  const key = `${nodeId}::${portName}`;
  if (visited.has(key)) return ["any"];
  visited.add(key);
  const node = ctx.nodes.find((n) => n.id === nodeId);
  if (!node || !isAlgorithmGraphNode(node)) return [];
  if (node.kind === 'intrinsic' && node.operation === 'array-assemble') return effectiveOutputType(nodeId, portName, ctx).tags;
  if (node.kind === 'intrinsic' && node.operation === 'if') return effectiveOutputType(nodeId, portName, ctx).tags;
  if (isPortalGraphNode(node)) return effectiveOutputType(nodeId, portName, ctx).tags;
  const pack = ctx.catalogByKey.get(
    `${node.algorithm_name}@${node.algorithm_version}`,
  );
  if (!pack) return [];
  const port = pack.outputs[portName];
  if (!port) return [];
  if (!port.tags_from) return [...port.tags];
  const feeder = ctx.edges.find(
    (e) => e.target === nodeId && e.targetHandle === port.tags_from,
  );
  if (!feeder) return [...port.tags];
  return walkTags(feeder.source, feeder.sourceHandle, ctx, visited);
}

// Walk ``dim_labels_from_input`` back to the ultimate producer. Own
// visited set — see the header on walkTags.
function invocationDimLabels(
  nodeId: string,
  portName: string,
  ctx: EdgeTypeCtx,
  visited: Set<string>,
): string[] | null {
  const key = `${nodeId}::${portName}`;
  if (visited.has(key)) return null;
  visited.add(key);
  const node = ctx.nodes.find((n) => n.id === nodeId);
  if (!node || !isAlgorithmGraphNode(node)) return null;
  const pack = ctx.catalogByKey.get(
    `${node.algorithm_name}@${node.algorithm_version}`,
  );
  if (!pack) return null;
  const port = pack.outputs[portName];
  if (!port) return null;

  if (port.dim_labels_from) {
    const pv = node.params[port.dim_labels_from];
    if (Array.isArray(pv) && pv.every((v) => typeof v === "string")) {
      return pv as string[];
    }
    return port.dim_labels ? [...port.dim_labels] : [];
  }

  if (port.dim_labels_from_input) {
    const feeder = ctx.edges.find(
      (e) => e.target === nodeId && e.targetHandle === port.dim_labels_from_input,
    );
    if (!feeder) return null;
    const upstream = walkDimLabels(feeder.source, feeder.sourceHandle, ctx, new Set(visited));
    if (upstream == null) return null;
    const drop = Math.max(0, port.dim_labels_drop_outer ?? 0);
    return drop >= upstream.length ? [] : upstream.slice(drop);
  }

  if (port.arrayed && port.tags_from && !port.dim_labels?.length) {
    const feeder = ctx.edges.find(e => e.target === nodeId && e.targetHandle === port.tags_from);
    if (!feeder) return null;
    const dims = walkDimLabels(feeder.source, feeder.sourceHandle, ctx, new Set(visited));
    return dims === null ? null : ["", ...dims];
  }
  return port.dim_labels?.length ? [...port.dim_labels] : port.arrayed ? [""] : [];
}

function walkDimLabels(nodeId: string, portName: string, ctx: EdgeTypeCtx, visited: Set<string>): string[] | null {
  const node = ctx.nodes.find(n => n.id === nodeId);
  if (!node || !isAlgorithmGraphNode(node)) return null;
  if (node.kind === 'intrinsic' && node.operation === 'array-assemble') return effectiveOutputType(nodeId, portName, ctx).dimLabels;
  if (node.kind === 'intrinsic' && node.operation === 'if') return effectiveOutputType(nodeId, portName, ctx).dimLabels;
  if (isPortalGraphNode(node)) return effectiveOutputType(nodeId, portName, ctx).dimLabels;
  const pack = ctx.catalogByKey.get(`${node.algorithm_name}@${node.algorithm_version}`);
  const dims = invocationDimLabels(nodeId, portName, ctx, new Set(visited));
  if (dims === null || !pack || !pack.arrayable || !node.arrayed_toggle) return dims;
  const next = new Set(visited).add(`${nodeId}::${portName}`);
  let outer = "";
  for (const edge of ctx.edges) {
    if (edge.target !== nodeId || !pack.inputs[edge.targetHandle] || pack.inputs[edge.targetHandle].scalar) continue;
    const upstream = walkDimLabels(edge.source, edge.sourceHandle, ctx, next);
    if (upstream?.length) { outer = upstream[0]; break; }
  }
  return [outer, ...dims];
}

export interface EdgeTypeCtx {
  nodes: readonly GraphNode[];
  edges: readonly GraphEdge[];
  catalogByKey: Map<string, CatalogPack>;
}

/** Resolve a source port's effective type. Prefers the backend's
 *  ``resolved_outputs`` (populated on every graph GET — see
 *  ``agent_graph_dict`` in gateway/workflows.py) so the frontend and
 *  agents agree on the effective type without duplicating the resolver.
 *  Falls back to a local walk for freshly-added palette drops that
 *  haven't been round-tripped through autosave yet. */
export function effectiveOutputType(
  nodeId: string,
  portName: string,
  ctx: EdgeTypeCtx,
): EdgeType {
  const node = ctx.nodes.find((n) => n.id === nodeId);
  if (!node || !isAlgorithmGraphNode(node)) return { tags: [], arrayed: false, dimLabels: [] };
  if (node.kind === 'intrinsic' && node.operation === 'array-assemble' && node.assembly) {
    const a = node.assembly;
    const inbound = ctx.edges.filter(e => e.target === nodeId);
    const anchor = inbound.find(e => e.targetHandle === a.type_anchor_slot)
      ?? a.slots.map(slot => inbound.find(e => e.targetHandle === slot)).find(Boolean);
    if (!anchor || portName !== 'out') return {tags: [], arrayed:true, dimLabels:[a.axis_label]};
    const element = effectiveOutputType(anchor.source, anchor.sourceHandle, {...ctx, edges:ctx.edges.filter(e => e.target !== nodeId)});
    return {...element, arrayed:true, dimLabels:[a.axis_label, ...(element.arrayed ? element.dimLabels : [])]};
  }
  if (isPortalGraphNode(node)) {
    if (node.operation !== 'portal-out' || portName !== 'out') {
      return { tags: [], arrayed: false, dimLabels: [] };
    }
    const resolved = resolveThroughPortals(ctx.nodes, ctx.edges, nodeId, portName);
    if (!resolved) {
      return { tags: ['any'], arrayed: false, dimLabels: [] };
    }
    return effectiveOutputType(resolved.nodeId, resolved.port, {
      ...ctx,
      nodes: ctx.nodes.filter((n) => n.id !== nodeId),
      edges: ctx.edges.filter((e) => e.source !== nodeId),
    });
  }
  if (node.kind === 'intrinsic' && node.operation === 'if') {
    const resolved = node.resolved_outputs?.[portName];
    if (resolved && resolved.tags.length > 0 && !resolved.tags.includes('any')) {
      return { tags: [...resolved.tags], arrayed: resolved.arrayed, dimLabels: [...resolved.dim_labels] };
    }
    const inbound = ctx.edges.filter(e => e.target === nodeId);
    const preferredPort = node.conditional?.status === 'resolved' ? node.conditional.selected_port : null;
    const feeder =
      (preferredPort ? inbound.find(e => e.targetHandle === preferredPort) : undefined)
      ?? inbound.find(e => e.targetHandle === 'true')
      ?? inbound.find(e => e.targetHandle === 'false');
    if (!feeder || portName !== 'out') return { tags: ['any'], arrayed: false, dimLabels: [] };
    return effectiveOutputType(feeder.source, feeder.sourceHandle, {
      ...ctx,
      edges: ctx.edges.filter(e => e.target !== nodeId),
    });
  }
  const pack = ctx.catalogByKey.get(
    `${node.algorithm_name}@${node.algorithm_version}`,
  );
  if (!pack) return { tags: [], arrayed: false, dimLabels: [] };
  const port = pack.outputs[portName];
  if (!port) return { tags: [], arrayed: false, dimLabels: [] };
  const logical = logicalArrayOutput(node, portName, ctx);
  if (logical) return logical;

  // Fast path: backend already resolved this port. Trust it.
  const resolved = node.resolved_outputs?.[portName];
  if (resolved) {
    return {
      tags: [...resolved.tags],
      arrayed: resolved.arrayed,
      dimLabels: [...resolved.dim_labels],
    };
  }

  // Local mirror for pre-autosave state. Two independent walks so a
  // port whose tags_from and dim_labels_from_input reference the same
  // upstream input doesn't self-poison its own cycle guard.
  const tags = port.tags_from ? walkTags(nodeId, portName, ctx, new Set()) : [...port.tags];
  const dimLabels = walkDimLabels(nodeId, portName, ctx, new Set()) ?? [];
  const arrayed = dimLabels.length > 0;

  return { tags, arrayed, dimLabels };
}

/** Compatibility facades for existing edge/inspector/snapshot consumers.
 * All display formatting is delegated to the IR renderer. */
export function formatTypeLabel(t: EdgeType): string {
  return renderPortType(typeFromLegacy(t), { mode: 'compact', runtime: runtimeFromSummary(t) });
}

export function formatTypeLabelLong(t: EdgeType): string {
  return renderPortType(typeFromLegacy(t), { mode: 'long', runtime: runtimeFromSummary(t) });
}
