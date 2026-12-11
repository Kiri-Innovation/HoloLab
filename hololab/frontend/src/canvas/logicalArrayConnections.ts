import type { CatalogPack, GraphNode } from '../wire';
import type { EdgeTypeCtx } from './edgeLabels';

type Offer = NonNullable<CatalogPack['array_outputs_by_node']>[string][string];
type Source = {offer: Offer; tags: string[]; offers: Record<string, Offer>};

function packFor(node: GraphNode, ctx: EdgeTypeCtx) {
  return ctx.catalogByKey.get(`${node.algorithm_name}@${node.algorithm_version}`);
}

function forPort(node: GraphNode, port: string, ctx: EdgeTypeCtx, visited: Set<string>): Source | undefined {
  if (visited.has(node.id) || node.arrayed_toggle) return;
  visited.add(node.id);
  const pack = packFor(node, ctx);
  const output = pack?.outputs[port];
  if (!pack || !output) return;
  const operation = pack.array_operation;
  if (operation?.output === port) {
    const upstream = operationSource(node, operation.input, ctx, visited);
    if (!upstream) return;
    if (operation.kind === 'slice' && upstream.offer.access.sliceable) return upstream;
    if (operation.kind === 'index' && upstream.offer.access.element === upstream.offer.type_ref
        && upstream.tags.length === 1
        && upstream.tags[0] === upstream.offer.type_ref.split('@')[0]) return upstream;
    return;
  }
  if (output.arrayed) return;
  const offers = Object.fromEntries(Object.entries(pack.array_outputs_by_node ?? {})
    .filter(([, ports]) => ports[port]).map(([id, ports]) => [id, ports[port]]));
  const candidates = Object.values(offers);
  const offer = node.assigned_node_id ? offers[node.assigned_node_id] : candidates[0];
  if (!offer || (!node.assigned_node_id && candidates.some(item => JSON.stringify(item) !== JSON.stringify(offer)))) return;
  return {offer, offers, tags: output.tags};
}

function operationSource(node: GraphNode, input: string, ctx: EdgeTypeCtx, visited: Set<string>) {
  const edge = ctx.edges.find(e => e.target === node.id && e.targetHandle === input);
  const source = ctx.nodes.find(n => n.id === edge?.source);
  return edge && source ? connectionSource(source, edge.sourceHandle, node, ctx, visited) : undefined;
}

function connectionSource(source: GraphNode, port: string, target: GraphNode, ctx: EdgeTypeCtx,
  visited = new Set<string>()): Source | undefined {
  const result = forPort(source, port, ctx, visited);
  if (!result) return;
  if (target.assigned_node_id && JSON.stringify(result.offers[target.assigned_node_id]) !== JSON.stringify(result.offer)) return;
  return result;
}

export function acceptsLogicalArray(source: GraphNode, port: string, target: GraphNode, input: string, ctx: EdgeTypeCtx) {
  const operation = packFor(target, ctx)?.array_operation;
  if (operation?.input !== input || target.arrayed_toggle) return false;
  const result = connectionSource(source, port, target, ctx);
  return !!result && (operation.kind !== 'slice' || result.offer.access.sliceable);
}

export function logicalArrayOutput(node: GraphNode, port: string, ctx: EdgeTypeCtx) {
  const operation = packFor(node, ctx)?.array_operation;
  if (operation?.output !== port || node.arrayed_toggle) return;
  const source = operationSource(node, operation.input, ctx, new Set([node.id]));
  if (!source || (operation.kind === 'slice' && !source.offer.access.sliceable)) return;
  const tags = operation.kind === 'length' ? ['int'] : operation.kind === 'slice' ? source.tags
    : [source.offer.access.element.split('@')[0]];
  return {tags, arrayed: false, dimLabels: []};
}
