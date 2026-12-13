import { expect, it } from 'vitest';
import { AnalysisGeneration, analyzeRequestBody } from './executionAnalysis';

it('a delayed old response cannot overwrite a new edit or a disposed request', async () => {
  const generation = new AnalysisGeneration();
  let completeOld!: () => void;
  let display = '';
  const old = generation.next();
  const pending = new Promise<void>(resolve => { completeOld = resolve; }).then(() => {
    if (generation.current(old)) display = 'old';
  });
  const next = generation.next();
  if (generation.current(next)) display = 'new';
  completeOld();
  await pending;
  expect(display).toBe('new');
  generation.next();
  expect(generation.current(next)).toBe(false);
});

it('includes case_id in /analyze payload only when Case-scoped', () => {
  const graph = { nodes: [], edges: [] } as any;
  expect(analyzeRequestBody(graph, 'default')).toEqual({ graph, case_id: 'default' });
  expect(analyzeRequestBody(graph, 'case-big')).toEqual({ graph, case_id: 'case-big' });
  expect(analyzeRequestBody(graph, null)).toEqual({ graph });
  expect(analyzeRequestBody(graph, undefined)).toEqual({ graph });
  expect(analyzeRequestBody(graph, '')).toEqual({ graph });
});
