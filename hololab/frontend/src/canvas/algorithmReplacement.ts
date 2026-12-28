import { int64Value } from "../exactIntegers";
import { capturePersistedInterface } from './interfaceSnapshot';
import type { Node } from '@xyflow/react';
import type { CatalogPack, GraphNode, ParamSpec, WorkflowGraph, PortTypeVariant, InputPortSpec } from '../wire';
import { canonicalPackageName, packageKey, samePackage } from '../packageIdentity';
import { declarationType } from '../types/legacyPortType';
import type { PortDeclaration } from '../types/portTypeIR';
import { algorithmNodeData } from './nodeMeta';
import { effectivePortArrayed, effectivePortDimLabels, portsCompatible } from '../tags';
import { validateConnection } from './connectionValidation';
import { effectiveOutputType, type EdgeTypeCtx } from './edgeLabels';
import { inlineError, reconcileInlineValues } from './inlineValues';

const stable = (value: unknown): string => JSON.stringify(value, (_key, item) =>
  item && typeof item === 'object' && !Array.isArray(item)
    ? Object.fromEntries(Object.keys(item).sort().map(key => [key, item[key]])) : item);

/** Exact declaration equality, not the asymmetric "can connect" relation. */
export function samePorts(a: CatalogPack, b: CatalogPack): boolean {
  const ports = (pack: CatalogPack) => [pack.inputs, pack.outputs].map((group, groupIndex) =>
    Object.fromEntries(Object.entries(group).map(([name, spec]) => {
      return [name, {
        tags: [...new Set(spec.tags)].sort(),
        required: groupIndex === 0 ? (spec as InputPortSpec).required ?? true : null,
        arrayed: !!spec.arrayed, scalar: !!spec.scalar, dim_labels: spec.dim_labels ?? [],
        // Axis-name matching is an input constraint. The resolved IR carries
        // its default on outputs too, where it is not a manifest contract.
        require_axis_label_match: groupIndex === 0 ? spec.require_axis_label_match ?? null : null,
        tags_from: spec.tags_from ?? null, dim_labels_from: spec.dim_labels_from ?? null,
        dim_labels_from_input: spec.dim_labels_from_input ?? null,
        dim_labels_drop_outer: spec.dim_labels_drop_outer ?? null,
        content_dims_from: spec.content_dims_from ?? null, any_of: (spec.any_of ?? []).map((v: PortTypeVariant) => ({tags:[...new Set(v.tags)].sort(),arrayed:!!v.arrayed,dim_labels:v.dim_labels ?? []})).sort((a: unknown,b: unknown)=>stable(a).localeCompare(stable(b))),
        ir: declarationType(spec),
      }];
    })));
  return !!a.arrayable === !!b.arrayable && stable(ports(a)) === stable(ports(b));
}

type GraphPortTypes = { schemaVersion: 1; inputs: Record<string, { declaration: PortDeclaration }>; outputs: Record<string, { declaration: PortDeclaration }> };

function graphPortTypes(value: unknown): GraphPortTypes | null {
  if (!value || typeof value !== 'object') return null;
  const candidate = value as Partial<GraphPortTypes>;
  if (candidate.schemaVersion !== 1 || !candidate.inputs || !candidate.outputs) return null;
  const complete = (ports: Record<string, { declaration: PortDeclaration }>) => Object.values(ports).every(port =>
    Array.isArray(port?.declaration?.tags) && (port.declaration.tags.length > 0 || !!port.declaration.any_of?.length) && typeof port.declaration.arrayed === 'boolean' && typeof port.declaration.scalar === 'boolean');
  return complete(candidate.inputs) && complete(candidate.outputs) ? candidate as GraphPortTypes : null;
}

/** Converts complete graph declarations into the existing strict type-IR baseline. */
export function replacementBaselineFromGraph(current: CatalogPack, portTypes: unknown, arrayedToggle?: boolean, arrayable?: boolean): CatalogPack | null {
  const types = graphPortTypes(portTypes);
  // A selected fan-out mode alone cannot prove the old pack's capability.
  if (!types || arrayedToggle || typeof arrayable !== 'boolean') return null;
  const inputs = Object.fromEntries(Object.entries(types.inputs).map(([name, port]) => [name, {
    ...port.declaration, storage: 'dir', required: true, description: null,
  }])) as CatalogPack['inputs'];
  const outputs = Object.fromEntries(Object.entries(types.outputs).map(([name, port]) => [name, {
    ...port.declaration, storage: 'dir', preview: null, description: null,
  }])) as CatalogPack['outputs'];
  return {...current, arrayable, inputs, outputs};
}
function versionDescending(a: string, b: string): number {
  const parse = (value: string) => /^(\d+)\.(\d+)\.(\d+)(?:-([^+]+))?(?:\+.*)?$/.exec(value);
  const av = parse(a), bv = parse(b);
  if (!av || !bv) return b.localeCompare(a, undefined, {numeric: true});
  for (let i = 1; i <= 3; i++) if (+av[i] !== +bv[i]) return +bv[i] - +av[i];
  if (!av[4] || !bv[4]) return Number(!bv[4]) - Number(!av[4]);
  const ap = av[4].split('.'), bp = bv[4].split('.');
  for (let i = 0; i < Math.max(ap.length, bp.length); i++) {
    if (ap[i] === undefined) return 1;
    if (bp[i] === undefined) return -1;
    if (ap[i] === bp[i]) continue;
    const an = /^\d+$/.test(ap[i]), bn = /^\d+$/.test(bp[i]);
    if (an !== bn) return an ? 1 : -1;
    return bn ? +bp[i] - +ap[i] : bp[i].localeCompare(ap[i]);
  }
  return 0;
}
export function replacementCandidates(current: CatalogPack, catalog: CatalogPack[]): CatalogPack[] {
  return catalog.filter(pack => !pack.name.startsWith("@builtin/") && samePorts(current, pack)).sort((a, b) => {
    const an = canonicalPackageName(a.name), bn = canonicalPackageName(b.name), name = canonicalPackageName(current.name);
    return Number(bn === name) - Number(an === name) || an.localeCompare(bn) ||
      versionDescending(a.version, b.version);
  });
}

/** Display loaded same-name versions alongside the existing approved targets. */
export function replacementChoices(current: CatalogPack, catalog: CatalogPack[], candidates: CatalogPack[]) {
  const name = canonicalPackageName(current.name);
  const sameName = new Map<string, {pack: CatalogPack; active: boolean; canReplace: boolean}>();
  const others = candidates.filter(pack => canonicalPackageName(pack.name) !== name)
    .map(pack => ({pack, active: false, canReplace: true}));
  for (const pack of catalog) {
    if (!pack.manifest_hash || pack.name.startsWith('@builtin/') || canonicalPackageName(pack.name) !== name) continue;
    const key = packageKey(pack.name, pack.version);
    if (sameName.has(key)) continue;
    const active = samePackage(current.name, current.version, pack.name, pack.version);
    sameName.set(key, {pack, active, canReplace: !active});
  }
  return [...Array.from(sameName.values()).sort((a, b) => versionDescending(a.pack.version, b.pack.version)), ...others];
}

/**
 * A deliberately weaker replacement proof for historical nodes whose complete
 * declaration has disappeared. It proves every port the graph actually uses;
 * unconnected, unknown ports remain unknown and are surfaced as such in the UI.
 */
export function replacementCandidatesFromConnections(
  nodeId: string, graph: WorkflowGraph, catalog: CatalogPack[],
): CatalogPack[] {
  const node = graph.nodes.find(candidate => candidate.id === nodeId);
  // A fan-out toggle changes interfaces globally. Without the historical pack
  // declaration we cannot prove that its semantics match a replacement.
  if (!node || node.arrayed_toggle) return [];
  const byId = new Map(graph.nodes.map(candidate => [candidate.id, candidate]));
  const byKey = new Map(catalog.map(pack => [`${pack.name}@${pack.version}`, pack]));
  const incoming = graph.edges.filter(edge => edge.target === nodeId);
  const outgoing = graph.edges.filter(edge => edge.source === nodeId);
  const wired = new Set(incoming.map(edge => edge.targetHandle));
  const inline = Object.entries(node.port_values ?? {}).filter(([name, value]) => !wired.has(name) && value != null);
  // With no observed interface, allowing every catalog package would be a
  // guess, not a graph-derived replacement.
  if (!incoming.length && !outgoing.length && !inline.length) return [];

  const sourceCompatible = (sourceNode: GraphNode, sourcePort: string, candidate: CatalogPack, targetPort: string): boolean => {
    const sourcePack = byKey.get(`${sourceNode.algorithm_name}@${sourceNode.algorithm_version}`);
    const output = sourcePack?.outputs[sourcePort];
    const input = candidate.inputs[targetPort];
    if (!output || !input) return false;
    const actualArrayed = effectivePortArrayed(output.arrayed, sourcePack!.arrayable, sourceNode.arrayed_toggle, output.scalar);
    const actualLabels = effectivePortDimLabels(output.arrayed, output.dim_labels, sourcePack!.arrayable, sourceNode.arrayed_toggle, output.scalar);
    return (input.any_of?.length ? input.any_of : [input]).some(variant => portsCompatible(
      output.tags, actualArrayed, variant.tags,
      effectivePortArrayed(variant.arrayed, candidate.arrayable, false, input.scalar), input.scalar,
      actualLabels, effectivePortDimLabels(variant.arrayed, variant.dim_labels, candidate.arrayable, false, input.scalar),
      input.require_axis_label_match ?? true,
    ));
  };
  const outputCompatible = (candidate: CatalogPack, sourcePort: string, targetNode: GraphNode, targetPort: string): boolean => {
    // View cards are observers: their existing connection validation does not
    // impose a data type, only the conventional `in` handle.
    if (targetNode.kind === 'view') return targetPort === 'in' && !!candidate.outputs[sourcePort];
    const targetPack = byKey.get(`${targetNode.algorithm_name}@${targetNode.algorithm_version}`);
    const output = candidate.outputs[sourcePort];
    const input = targetPack?.inputs[targetPort];
    if (!output || !input || targetNode.arrayed_toggle) return false;
    const actualArrayed = effectivePortArrayed(output.arrayed, candidate.arrayable, false, output.scalar);
    const actualLabels = effectivePortDimLabels(output.arrayed, output.dim_labels, candidate.arrayable, false, output.scalar);
    return (input.any_of?.length ? input.any_of : [input]).some(variant => portsCompatible(
      output.tags, actualArrayed, variant.tags,
      effectivePortArrayed(variant.arrayed, targetPack!.arrayable, false, input.scalar), input.scalar,
      actualLabels, effectivePortDimLabels(variant.arrayed, variant.dim_labels, targetPack!.arrayable, false, input.scalar),
      input.require_axis_label_match ?? true,
    ));
  };

  return catalog.filter(candidate => !candidate.name.startsWith('@builtin/') &&
    incoming.every(edge => {
      const source = byId.get(edge.source);
      return !!source && source.kind !== 'view' && source.kind !== 'comment' && sourceCompatible(source, edge.sourceHandle, candidate, edge.targetHandle);
    }) &&
    outgoing.every(edge => {
      const target = byId.get(edge.target);
      return !!target && outputCompatible(candidate, edge.sourceHandle, target, edge.targetHandle);
    }) &&
    inline.every(([name, value]) => {
      const input = candidate.inputs[name];
      return !!input && inlineError(input, value, false) === null;
    }) &&
    // A replacement must not silently introduce a required input which this
    // graph neither wires nor supplies inline. Optional new ports are safe.
    Object.entries(candidate.inputs).every(([name, input]) => !input.required || wired.has(name) || inline.some(([inlineName]) => inlineName === name)),
  ).sort((a, b) => {
    const an = canonicalPackageName(a.name), bn = canonicalPackageName(b.name);
    return an.localeCompare(bn) || versionDescending(a.version, b.version);
  });
}
function compatibleSpec(a: ParamSpec, b: ParamSpec): boolean {
  return (a.type === b.type && (a.items ?? null) === (b.items ?? null)) || (a.type === 'int' && b.type === 'float');
}
function accepts(spec: ParamSpec, value: unknown): boolean {
  if (value == null) return spec.optional;
  if (spec.type === 'enum') return !!spec.values?.includes(value as string | number);
  if (spec.type === 'int') {
    const integer = int64Value(value);
    return integer !== undefined && (spec.min == null || integer >= spec.min) && (spec.max == null || integer <= spec.max);
  }
  if (spec.type === 'float') return typeof value === 'number' && Number.isFinite(value)
    && (spec.min == null || value >= spec.min) && (spec.max == null || value <= spec.max);
  if (spec.type === 'bool') return typeof value === 'boolean';
  if (spec.type === 'string' || spec.type === 'path') return typeof value === 'string';
  if (spec.type === 'array') return Array.isArray(value) && (!spec.items || value.every(item => accepts({...spec, type: spec.items!, items: null, optional: false}, item)));
  return false;
}
export type ReplacementParameterChange = { name: string; from: unknown; to: unknown; reason: string };

function isZeroBasedFrameSkipUpgrade(current: CatalogPack, target: CatalogPack, name: string): boolean {
  return name === 'skip'
    && canonicalPackageName(current.name) === 'builtin/frame-extraction'
    && ['0.2.0', '0.2.1'].includes(current.version)
    && canonicalPackageName(target.name) === 'builtin/frame-extraction'
    && target.version === '0.2.2';
}

function replacementParameters(data: NonNullable<ReturnType<typeof algorithmNodeData>>, target: CatalogPack) {
  const params: Record<string, unknown> = {}, bindings: Record<string, string> = {};
  const retained = new Set<string>();
  const changes: ReplacementParameterChange[] = [];
  for (const [name, spec] of Object.entries(target.params)) {
    const old = (data.replacementBaseline ?? data.pack).params[name];
    const value = Object.prototype.hasOwnProperty.call(data.params ?? {}, name) ? data.params![name] : old?.default;
    const zeroBased = isZeroBasedFrameSkipUpgrade(data.pack, target, name) && typeof value === 'number';
    const migrated = zeroBased ? Math.max(0, value - 1) : value;
    if (old && compatibleSpec(old, spec) && accepts(spec, migrated)) {
      params[name] = structuredClone(migrated); retained.add(name);
      if (zeroBased) changes.push({name, from: value, to: migrated, reason: value === 0 ? '全量，语义已升级' : '保持抽帧行为'});
    } else if (spec.default !== undefined) {
      params[name] = structuredClone(spec.default);
      if (value !== undefined && value !== spec.default) changes.push({name, from: value, to: spec.default, reason: '目标版本默认值'});
    }
    // Bound values are validated against workflow variable declarations by the existing editor.
    if (old && stable({...old, default: null, description: null, pinned: false, group: null}) === stable({...spec, default: null, description: null, pinned: false, group: null}) && data.param_bindings?.[name]) {
      bindings[name] = data.param_bindings[name]; retained.add(name);
    }
  }
  return {params, bindings, retained, changes};
}

/** Parameter values that a selected replacement will transform before saving. */
export function replacementParameterChanges(node: Node<Record<string, unknown>>, target: CatalogPack): ReplacementParameterChange[] {
  const data = algorithmNodeData(node.data);
  return data ? replacementParameters(data, target).changes : [];
}

export function replaceAlgorithm(node: Node<Record<string, unknown>>, target: CatalogPack, connectionInferred = false): Node<Record<string, unknown>> {
  const data = algorithmNodeData(node.data);
  const baseline = data?.replacementBaseline ?? data?.pack;
  if (!data || !baseline || data.assembly || data.pack.name.startsWith('@builtin/') || target.name.startsWith('@builtin/')
      || samePackage(data.pack.name, data.pack.version, target.name, target.version)) return node;
  const sameId = canonicalPackageName(data.pack.name) === canonicalPackageName(target.name);
  if (sameId ? !target.manifest_hash : !connectionInferred && !samePorts(baseline, target)) return node;
  const {params, bindings, retained} = replacementParameters(data, target);
  return {...node, data: {...data, pack: target, replacementBaseline: target, interface_snapshot: capturePersistedInterface(target), replacementBasis: undefined, replacementMode: 'strict', code_identity: null, params, param_bindings: bindings,
    arrayed_toggle: !!(data.arrayed_toggle && target.arrayable),
    local_params: data.local_params?.filter(name => retained.has(name)),
  }};
}

/** Validate existing handles against the replacement, with the current canvas as context. */
export function replacementDisconnects(
  replacement: Node<Record<string, unknown>>, context: EdgeTypeCtx, viewIds: ReadonlySet<string>,
) {
  const data = algorithmNodeData(replacement.data)!;
  const {id} = replacement;
  const pack = data.pack;
  const ctx: EdgeTypeCtx = {
    ...context,
    nodes: context.nodes.map(node => node.id === id ? {
      ...node, algorithm_name: pack.name, algorithm_version: pack.version,
      arrayed_toggle: data.arrayed_toggle, params: data.params ?? {}, resolved_outputs: undefined,
    } : node),
    catalogByKey: new Map(context.catalogByKey).set(`${pack.name}@${pack.version}`, pack),
  };
  // Check inputs first. Output types can depend on whichever inputs survive.
  const incident = [...context.edges.filter(edge => edge.target === id),
    ...context.edges.filter(edge => edge.source === id && edge.target !== id)];
  const byId = new Map(ctx.nodes.map(node => [node.id, node]));
  const removed = [];
  for (const edge of incident) {
    const withoutEdge = {...ctx, edges: ctx.edges.filter(other => other.id !== edge.id)};
    const target = byId.get(edge.target);
    const input = ctx.catalogByKey.get(`${target?.algorithm_name}@${target?.algorithm_version}`)?.inputs[edge.targetHandle];
    const view = viewIds.has(edge.target);
    const knownInput = view || target?.kind === 'intrinsic' || !!(input?.tags.length || input?.any_of?.length);
    // Connection validation accepts a view regardless of type, but even a
    // view needs a surviving source port. Empty tags on other peers can be
    // placeholder declarations and cannot prove a match against a wildcard.
    const knownOutput = view
      ? !!pack.outputs[edge.sourceHandle]
      : effectiveOutputType(edge.source, edge.sourceHandle, withoutEdge).tags.length > 0;
    if (!knownInput || !knownOutput || !validateConnection(edge, withoutEdge, viewIds).ok) {
      removed.push(edge);
      ctx.edges = withoutEdge.edges;
    }
  }
  return removed;
}

export function reconcileReplacementInputs(node: Node<Record<string, unknown>>, wired: string[]) {
  const data = algorithmNodeData(node.data)!;
  const fanout = !!(data.arrayed_toggle && data.pack.arrayable);
  const inputs = data.pack.inputs;
  const retained = Object.fromEntries(Object.entries(data.port_values ?? {}).filter(([name, value]) =>
    Object.hasOwn(inputs, name) && !inlineError(inputs[name], value, fanout)));
  return {...node, data: {...node.data, port_values: reconcileInlineValues(inputs, retained, wired, fanout)}};
}
