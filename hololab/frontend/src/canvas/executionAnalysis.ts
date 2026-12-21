import { readExactJSON } from "../exactIntegers";
import { isRunDispatchActive, onRunDispatchChange, waitUntilNoRunDispatch } from "../runPriority";
import { useEffect, useMemo, useRef, useState } from 'react';
import type { ConditionalRouting, SnapshotJob, WorkflowGraph } from '../wire';
import type { NodeStaleness } from './staleness';
import { analysisSignatures, type AnalysisContext } from './analysisInputs';
import { analysisMetrics } from './analysisMetrics';
import { pendingAlgorithmChanges } from './pendingAlgorithmChanges';

export type CanvasJob = SnapshotJob & { snapshot_id: string; historical_only?: boolean };

export interface ExecutionAnalysis {
  issues?: {kind: string; node_id?: string; edge_id?: string; message: string}[];
  canvas_jobs?: CanvasJob[];
  revision: string;
  graph: WorkflowGraph;
  staleness: Record<string, NodeStaleness | null>;
  diff: { description: string }[];
  environment_params: Record<string, string[]>;
  routing?: ConditionalRouting | null;
}

/** Request generations, not response arrival order, decide which result is current. */
export class AnalysisGeneration {
  private sequence = 0;
  next() { return ++this.sequence; }
  current(value: number) { return value === this.sequence; }
}

export function analyzeRequestBody(graph: WorkflowGraph, caseId?: string | null) {
  return caseId ? { graph, case_id: caseId } : { graph };
}

export function useExecutionAnalysis(workflow: string | null, graph: WorkflowGraph, context?: AnalysisContext | null) {
  const [refresh, setRefresh] = useState(0);
  const caseId = context?.caseId ?? null;
  const signatures = useMemo(() => analysisSignatures(graph, context), [
    graph, caseId, context?.snapshotId, context?.snapshotGraph, context?.jobs,
    context?.catalog, context?.devices, context?.reconnect,
  ]);
  const key = useMemo(
    () => JSON.stringify([workflow, signatures.edit, signatures.baseline]),
    [workflow, signatures],
  );
  const generation = useRef(new AnalysisGeneration());
  type Result = { workflow: string; key: string; edit: string; baseline: string; data?: ExecutionAnalysis; error?: string };
  const [result, setResult] = useState<Result>();
  const [lastSuccess, setLastSuccess] = useState<Result>();
  // Schedule after completion: slow analysis must not be aborted by a timer.
  // Pause periodic polling while the tab is hidden or a manual run click is
  // in flight so background tabs and run clicks do not contend for HTTP/1.1
  // slots or Gateway worker threads.
  useEffect(() => {
    if (!workflow || !result || result.key !== key) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const schedule = () => {
      if (timer !== undefined) clearTimeout(timer);
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
      if (isRunDispatchActive()) return;
      timer = setTimeout(() => setRefresh(n => n + 1), 5000);
    };
    schedule();
    const onVisibility = () => schedule();
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibility);
    const stopPriority = onRunDispatchChange(schedule);
    return () => {
      if (timer !== undefined) clearTimeout(timer);
      if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibility);
      stopPriority();
    };
  }, [workflow, result, key]);
  useEffect(() => { setResult(undefined); setLastSuccess(undefined); }, [workflow, caseId]);
  useEffect(() => {
    const id = generation.current.next();
    if (!workflow) return;
    const abort = new AbortController();
    let pending = false;
    const timer = setTimeout(() => {
      void waitUntilNoRunDispatch().then(() => {
        if (abort.signal.aborted || !generation.current.current(id)) return;
        pending = true;
        analysisMetrics.sent++;
        void fetch(`/api/workflows/${encodeURIComponent(workflow)}/analyze`, {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(analyzeRequestBody(graph, caseId)), signal: abort.signal,
          priority: 'low',
        } as RequestInit).then(async response => {
          const data = await readExactJSON<ExecutionAnalysis & { detail?: unknown }>(response);
          if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '无法解析当前配置');
          if (!data.graph || !data.staleness || !Array.isArray(data.diff)) throw new Error('Gateway 尚未提供有效配置检查');
          if (generation.current.current(id)) {
            analysisMetrics.completed++;
            const next = {workflow,key,edit:signatures.edit,baseline:signatures.baseline,data};
            setResult(next); setLastSuccess(next);
          }
        }).catch(error => {
          if (!abort.signal.aborted && generation.current.current(id)) {
            analysisMetrics.failed++;
            setResult({workflow,key,edit:signatures.edit,baseline:signatures.baseline,error:String(error.message)});
          }
        }).finally(() => {pending=false;});
      });
    }, 200);
    return () => { clearTimeout(timer); if(pending) analysisMetrics.cancelled++; abort.abort(); generation.current.next(); };
  // Semantic edits, baseline changes, and completed-request polling refresh evidence.
  }, [key, refresh]);
  const current = result?.workflow === workflow && result?.key === key ? result : undefined;
  const previous = lastSuccess?.workflow === workflow ? lastSuccess : undefined;
  // SWR keeps useful runtime evidence, but a package replacement is already
  // known locally. Do not keep displaying its old 'clean' verdict until RPCs finish.
  const data = useMemo(() => current?.data ?? (previous?.data
    ? pendingAlgorithmChanges(graph, previous.data) : undefined),
    [key, current?.data, previous?.data]);
  const status = current?.error ? 'error' : current?.data ? 'ready' : data ? 'checking' : 'unchecked';
  return {data, error:current?.error, status,
    // Evidence identity is separate from the Gateway's configuration revision.
    resultEdit: previous?.edit, resultBaseline: previous?.baseline,
    edit:signatures.edit, baseline:signatures.baseline, isCurrent:status === 'ready',
    message: status === 'error' ? `检查失败：${current?.error}${data ? '；保留上次结论' : ''}`
      : status === 'checking' ? '检查中，保留上次结论'
      : status === 'unchecked' ? '尚未检查' : undefined,
  };
}
