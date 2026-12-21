import { stalenessEqual, type NodeStaleness } from './staleness';
import { analysisMetrics } from './analysisMetrics';
import type { ConditionalDecision, ConditionalRouting } from '../wire';

function decisionEqual(a: ConditionalDecision | null | undefined, b: ConditionalDecision | null | undefined): boolean {
  if (a === b) return true;
  if (a == null || b == null) return a == null && b == null;
  return JSON.stringify(a) === JSON.stringify(b);
}

/** Preserve node AND array identity when Gateway evidence hasn't changed. */
export function applyStaleness<T extends {id:string; data:any}>(
  nodes: T[],
  states: Record<string, NodeStaleness | null>,
  routing?: ConditionalRouting | null,
): T[] {
  const inactiveSet = routing ? new Set(routing.inactive_nodes) : null;
  const decisions = routing?.decisions ?? null;
  let changed = false;
  const next = nodes.map(n => {
    const value = states[n.id] ?? null;
    const branchInactive = inactiveSet ? inactiveSet.has(n.id) : false;
    const conditionalDecision = decisions?.[n.id] ?? null;
    if (
      stalenessEqual(n.data.staleness, value) &&
      Boolean(n.data.branchInactive) === branchInactive &&
      decisionEqual(n.data.conditionalDecision, conditionalDecision)
    ) {
      return n;
    }
    changed = true;
    analysisMetrics.replaced++;
    return {
      ...n,
      data: {
        ...n.data,
        staleness: value,
        branchInactive,
        conditionalDecision,
      },
    };
  });
  return changed ? next : nodes;
}
