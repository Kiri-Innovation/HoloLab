import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { createPortal } from "react-dom";
import { NODE_DRAWER_VIEWER_WIDTH } from "./previewDimensions";
import { CaseCellPreviews } from "./CaseCellPreviews";
import { CaseDropdown } from "./CaseDropdown";
import { ApiError, getSnapshot, patchRun, submitTimedCaseNode } from "../api";
import { reportRunTiming, startRunTiming } from "../runTiming";
import { readExactJSON } from "../exactIntegers";
import { newId } from "../newId";
import type { CasePreviewNodes, ComputeNode, SnapshotDetail } from "../wire";
import "./cases.css";

export const DEFAULT_CASE = "default";
const ACTIVE = new Set(["queued", "running", "recovering"]);

type Values = Record<string, unknown>;
const EMPTY_VALUES: Values = {};
type Case = { case_id: string; name: string; values: Values; revision: number | string };
type Version = { version_id: string; created_ts: number; favorite: boolean; note: string | null; snapshot_id: string | null };
type Attempt = {
  attempt_id: string;
  case_id: string;
  version_id: string;
  batch_id: string;
  case_revision: string;
  snapshot_id: string | null;
  state: string;
  error: string | null;
  target_node_id?: string | null;
  snapshot_published?: boolean;
  provenance: "executed" | "inherited" | "mixed" | null;
  inherited_nodes: number;
  executed_nodes: number;
};
type RunMode = "full" | "incremental";
type CaseData = { cases: Case[]; versions: Version[]; attempts: Attempt[] };
const EMPTY: CaseData = { cases: [], versions: [], attempts: [] };

async function caseApi<T>(wid: string, suffix = "", method = "GET", body?: unknown): Promise<T> {
  const response = await fetch(`/api/workflows/${encodeURIComponent(wid)}/cases${suffix}`, {
    method,
    ...(body === undefined ? {} : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    throw new ApiError(response.status, payload.detail ?? response.statusText);
  }
  return readExactJSON<T>(response);
}

export function useCases(wid: string | null, refreshSignal: number) {
  const [scoped, setScoped] = useState<{ wid: string; data: CaseData }>();
  const [selection, setSelection] = useState<{ wid: string; id: string }>();
  const [edits, setEdits] = useState<Record<string, { values: Values; revision: Case["revision"] }>>({});
  const [snapshots, setSnapshots] = useState<Record<string, SnapshotDetail>>({});
  const [matrixOpen, setMatrixOpen] = useState(false);
  const matrixTrigger = useRef<HTMLButtonElement>(null);
  const [allVersions, setAllVersions] = useState(false);
  const [error, setError] = useState("");
  const currentWid = useRef(wid);
  currentWid.current = wid;
  const editsRef = useRef(edits);
  editsRef.current = edits;
  const saving = useRef(new Map<string, Promise<Case["revision"]>>());
  const refreshGeneration = useRef(0);
  const data = scoped?.wid === wid ? scoped.data : EMPTY;
  const storedSelection = wid ? sessionStorage.getItem(`hololab.case.${wid}`) : null;
  const preferred = selection?.wid === wid ? selection?.id : storedSelection;
  const selected = preferred && (!data.cases.length || data.cases.some(c => c.case_id === preferred))
    ? preferred : DEFAULT_CASE;
  const draft = edits[selected];
  const currentCase = data.cases.find(c => c.case_id === selected);
  const latest = data.attempts.find(a => a.case_id === selected);
  const effective = latest?.snapshot_id ? latest : latest?.target_node_id && !latest.snapshot_published ? data.attempts.find(a =>
    a.snapshot_id && a.case_id === selected && a.version_id === latest.version_id &&
    a.case_revision === latest.case_revision) : undefined;
  const snapshot = effective?.snapshot_id ? snapshots[effective.snapshot_id] : undefined;
  const caseScoped = selected !== DEFAULT_CASE || data.cases.length > 1 || !!latest;
  const active = data.attempts.some(a => ACTIVE.has(a.state));

  const refresh = useCallback(async () => {
    if (!wid) return;
    const generation = ++refreshGeneration.current;
    try {
      const payload = await caseApi<CaseData>(wid, allVersions ? "?all_versions=true" : "");
      if (!Array.isArray(payload?.cases)) return;
      if (currentWid.current === wid && refreshGeneration.current === generation) {
        setScoped({ wid, data: payload });
      }
    } catch (err) {
      if (currentWid.current === wid && refreshGeneration.current === generation) setError(String(err));
    }
  }, [wid, allVersions]);

  useEffect(() => {
    setError("");
    void refresh();
  }, [refresh, refreshSignal]);

  useEffect(() => {
    if (!wid) return;
    const timer = window.setInterval(() => void refresh(), active || matrixOpen ? 1200 : 4500);
    return () => window.clearInterval(timer);
  }, [wid, active, matrixOpen, refresh]);

  const sid = effective?.snapshot_id;
  const state = effective?.state;
  useEffect(() => {
    if (!sid) return;
    let cancelled = false;
    let updating = false;
    const load = async () => {
      if (updating) return;
      updating = true;
      try {
        const result = await getSnapshot(sid);
        if (!cancelled) setSnapshots(previous => ({ ...previous, [sid]: result }));
      } catch (err) {
        if (!cancelled) setError(String(err));
      } finally {
        updating = false;
      }
    };
    void load();
    const timer = state && ACTIVE.has(state) ? window.setInterval(() => void load(), 1200) : undefined;
    return () => { cancelled = true; window.clearInterval(timer); };
  }, [sid, state]);

  const select = (id: string) => {
    if (!wid) return;
    sessionStorage.setItem(`hololab.case.${wid}`, id);
    setSelection({ wid, id });
  };
  const edit = (values: Values) => {
    if (!currentCase || selected === DEFAULT_CASE) return;
    const next = { ...editsRef.current, [selected]: { values, revision: draft?.revision ?? currentCase.revision } };
    editsRef.current = next;
    setEdits(next);
  };
  const save = async (cid: string) => {
    if (!wid) return;
    const prior = saving.current.get(cid);
    const priorRevision = prior ? await prior : undefined;
    const pending = editsRef.current[cid];
    if (!pending) return priorRevision;
    const task = (async () => {
      const result = await caseApi<Case>(wid, `/${encodeURIComponent(cid)}/values`, "PUT", pending);
      const next = { ...editsRef.current };
      if (next[cid] === pending) delete next[cid];
      else if (next[cid]) next[cid] = { ...next[cid], revision: result.revision };
      editsRef.current = next;
      setEdits(next);
      ++refreshGeneration.current;
      setScoped(previous => previous?.wid === wid ? {
        wid, data: { ...previous.data, cases: previous.data.cases.map(row => row.case_id === cid ? { ...row, ...result } : row) },
      } : previous);
      return result.revision;
    })();
    saving.current.set(cid, task);
    try { return await task; } finally { saving.current.delete(cid); }
  };
  const create = async (name: string) => {
    if (!wid) return false;
    setError("");
    await save(selected);
    const row = await caseApi<Case>(wid, "", "POST", { name, copy_from: selected });
    await refresh();
    if (currentWid.current === wid) select(row.case_id);
    return true;
  };
  const rename = async (id: string, name: string) => {
    if (!wid) return;
    const row = await caseApi<Pick<Case, "case_id" | "name">>(wid, `/${encodeURIComponent(id)}/name`, "PATCH", { name });
    ++refreshGeneration.current;
    setScoped(previous => previous?.wid === wid ? {
      wid, data: { ...previous.data, cases: previous.data.cases.map(item => item.case_id === id ? { ...item, name: row.name } : item) },
    } : previous);
  };
  const reloadValues = async () => {
    if (!draft || !window.confirm("放弃当前 Case 中未保存的值？")) return;
    await refresh();
    const next = { ...editsRef.current };
    delete next[selected];
    editsRef.current = next;
    setEdits(next);
  };
  const starVersion = async (version: Version) => {
    if (!wid) return;
    try {
      if (version.snapshot_id) await patchRun(wid, version.snapshot_id, { favorite: !version.favorite });
      else await caseApi(wid, `/versions/${version.version_id}`, "PATCH", { favorite: !version.favorite });
      await refresh();
    } catch (err) { setError(String(err)); }
  };

  // Keep the idempotency key when an answer is lost. A successful request
  // clears it so an explicit later retry submits a fresh full execution.
  const batchKeys = useRef(new Map<string, string>());
  const run = async (ids: string[], versionId: string | null = null, mode: RunMode = "incremental") => {
    if (!wid) return;
    setError("");
    const key = JSON.stringify([wid, versionId, [...ids].sort(), mode]);
    const batchId = batchKeys.current.get(key) ?? newId();
    batchKeys.current.set(key, batchId);
    try {
      await Promise.all(ids.map(save));
      await caseApi(wid, "/batches", "POST", { batch_id: batchId, version_id: versionId, case_ids: ids, mode });
      batchKeys.current.delete(key);
      await refresh();
    } catch (err) {
      setError(String(err));
      throw err;
    }
  };

  const manualInFlight = useRef(new Set<string>());
  const runNode = async (nodeId: string, saveWorkflow: () => Promise<void>, timing?: {
    inputAt: number; setTimeoutHandler: (callback: () => void) => void;
  }) => {
    if (!wid || !currentCase) throw new Error("Case 正在加载，请稍后重试。");
    const cid = currentCase.case_id;
    const slot = JSON.stringify([wid, cid, nodeId]);
    if (manualInFlight.current.has(slot)) return;
    manualInFlight.current.add(slot);
    const started = performance.now();
    const operation = timing && startRunTiming(wid, nodeId, timing.inputAt, "case_node");
    if (operation && timing) timing.setTimeoutHandler(() => reportRunTiming(operation, "timeout", {
      ui_timeout_ms: performance.now() - timing.inputAt,
    }));
    try {
      await saveWorkflow();
      if (currentWid.current !== wid) throw new Error("工作流已切换，请重新运行节点。");
      let revision = await save(cid) ?? currentCase.revision;
      if (cid === DEFAULT_CASE) {
        const latestCases = await caseApi<CaseData>(wid);
        revision = latestCases.cases.find(row => row.case_id === cid)?.revision ?? revision;
      }
      const requestKey = JSON.stringify([slot, revision]);
      const batchId = batchKeys.current.get(requestKey) ?? newId();
      batchKeys.current.set(requestKey, batchId);
      const saved = performance.now();
      await submitTimedCaseNode(
        `/api/workflows/${encodeURIComponent(wid)}/cases/${encodeURIComponent(cid)}/nodes/${encodeURIComponent(nodeId)}/run`,
        { batch_id: batchId, case_revision: revision }, operation,
      );
      if (timing) reportRunTiming(operation, "summary", {
        outcome: "accepted", request_id: batchId,
        input_delay_ms: Math.max(0, started - timing.inputAt),
        save_duration_ms: saved - started, click_to_save_ms: saved - timing.inputAt,
        click_to_dispatch_response_ms: performance.now() - timing.inputAt,
      });
      batchKeys.current.delete(requestKey);
      await refresh();
    } finally {
      manualInFlight.current.delete(slot);
    }
  };

  const canvasJobs = useMemo(() => snapshot?.jobs.map(job => ({
    ...job, snapshot_id: snapshot.snapshot_id,
  })) ?? [], [snapshot]);

  return {
    data, selected, select, caseScoped, latest, snapshot, canvasJobs, currentCase,
    values: draft?.values ?? currentCase?.values ?? EMPTY_VALUES,
    allVersions, setAllVersions, starVersion, reloadValues,
    dirty: !!draft, edit, save, create, rename, run, runNode, matrixOpen, setMatrixOpen, matrixTrigger, error, setError,
  };
}

type CasesState = ReturnType<typeof useCases>;
const labels: Record<string, string> = {
  queued: "排队", running: "运行中", recovering: "恢复中", done: "完成",
  failed: "失败", cancelled: "已取消", interrupted: "已中断",
};

export function CaseSelector({ cases, beforeRun, onOpen }: {
  cases: CasesState; beforeRun: () => Promise<void>; onOpen: (snapshotId: string) => void;
}) {
  return <div className="hl-case-selector nodrag nopan">
    <CaseDropdown rows={cases.data.cases} selected={cases.selected} onSelect={cases.select}
      onRename={cases.rename} onCreate={async name => {
        await beforeRun();
        return cases.create(name);
      }} />
    <button ref={cases.matrixTrigger} type="button" className="hl-icon-button hl-button--ghost hl-case-matrix-toggle"
      aria-label="快照 × Cases" title="打开全屏 Cases 矩阵" aria-haspopup="dialog" aria-expanded={cases.matrixOpen}
      onClick={() => cases.setMatrixOpen(!cases.matrixOpen)}>
      <svg aria-hidden="true" width="15" height="15" viewBox="0 0 16 16" fill="none"
        stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" strokeLinejoin="round">
        <rect x="2" y="2.5" width="12" height="11" rx="1.5" />
        <path d="M2 6.25h12M6.25 6.25v7.25M2 10h12" />
      </svg>
    </button>
    {cases.latest && <span role="status">
      最近运行 · {attemptLabel(cases.latest)}
      {cases.latest.snapshot_id && <button type="button" onClick={() => onOpen(cases.latest!.snapshot_id!)}>
        版本 {cases.latest.version_id.slice(0, 8)}
      </button>}
      {(cases.dirty || String(cases.currentCase?.revision) !== cases.latest.case_revision) && " · 使用历史 Case 值"}
      {cases.latest.error && ` · ${cases.latest.error}`}
    </span>}
    {cases.error && <span role="alert">{cases.error}</span>}
  </div>;
}

export function CasesMatrix({ cases, onOpen, beforeRun, workflowId, previewNodes, computeNodesById }: {
  cases: CasesState; onOpen: (id: string) => void; beforeRun: () => Promise<void>;
  workflowId: string; previewNodes: CasePreviewNodes; computeNodesById: Record<string, ComputeNode>;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const scrollRoot = useRef<HTMLDivElement>(null);
  const [expanded, setExpanded] = useState<string | null>(null);
  useEffect(() => {
    const modal = dialog.current;
    modal?.showModal();
    return () => modal?.close();
  }, []);
  const close = () => {
    dialog.current?.close();
    cases.matrixTrigger.current?.focus();
    cases.setMatrixOpen(false);
  };
  const openSnapshot = (id: string) => {
    close();
    onOpen(id);
  };
  const [versionId, setVersionId] = useState<string>();
  const [checked, setChecked] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const { versions, attempts } = cases.data;
  // Commit cells in table order. A new set of columns or rows restarts
  // the metadata queue and unmounts viewers from the old selection.
  const gridKey = JSON.stringify([
    versions.map(item => item.version_id), cases.data.cases.map(item => item.case_id),
  ]);
  const version = versions.find(v => v.version_id === versionId) ?? versions[0];
  const cells = new Map<string, Attempt[]>();
  for (const attempt of attempts) {
    const key = JSON.stringify([attempt.case_id, attempt.version_id]);
    const history = cells.get(key) ?? [];
    history.push(attempt);
    cells.set(key, history);
  }
  const expandedVersion = expanded ? (JSON.parse(expanded) as string[])[1] : undefined;
  const hasExpandedColumn = versions.some(item => item.version_id === expandedVersion);
  const tableWidth = `calc(var(--hl-case-name-width) + var(--hl-case-version-width) * ${versions.length - Number(hasExpandedColumn)}${hasExpandedColumn ? " + var(--hl-case-expanded-width)" : ""})`;
  return createPortal(<dialog ref={dialog} className="hl-cases-matrix nodrag nopan nowheel"
    style={{ "--hl-case-viewer-width": `${NODE_DRAWER_VIEWER_WIDTH}px` } as CSSProperties}
    aria-label="快照 × Cases" onCancel={event => { event.preventDefault(); close(); }}>
    <header><strong>快照 × Cases</strong>
      <label><input type="checkbox" checked={cases.allVersions} onChange={e => {
        setExpanded(null);
        cases.setAllVersions(e.target.checked);
      }} />显示全部版本</label>
      <button type="button" autoFocus onClick={close}>关闭</button>
    </header>
    <form onSubmit={async event => {
      event.preventDefault();
      if (!version) return;
      setBusy(true);
      const mode = (event.nativeEvent as SubmitEvent).submitter?.getAttribute("value");
      try { await beforeRun(); await cases.run(checked, version.version_id, mode === "full" ? "full" : "incremental"); }
      catch (err) { cases.setError(String(err)); }
      finally { setBusy(false); }
    }}>
      <label>批测版本 <select aria-label="批测版本" value={version?.version_id ?? ""} onChange={event => setVersionId(event.target.value)}>
        {versions.map(v => <option key={v.version_id} value={v.version_id}>{versionLabel(v)}</option>)}
      </select></label>
      <button type="submit" value="incremental" disabled={busy || !version || !checked.length}>增量运行所选 Cases</button>
      <button type="submit" value="full" disabled={busy || !version || !checked.length}>全量运行所选 Cases</button>
    </form>
    {!previewNodes.input && !previewNodes.output && <p className="hl-cases-preview-hint">
      尚未设置格位预览。关闭矩阵后，在画布上右键可运行节点，选择「标记为输入预览」或「标记为输出预览」。
    </p>}
    {cases.error && <p role="alert">{cases.error}</p>}
    {!versions.length && <p>工作流还没有快照。运行当前画布即可创建版本。</p>}
    <div className="hl-cases-grid-scroll" ref={scrollRoot}><table style={{ width: tableWidth }}>
      <colgroup><col className="hl-case-name-col" />{versions.map(v => <col key={v.version_id}
        className={v.version_id === expandedVersion ? "hl-case-version-col-expanded" : "hl-case-version-col"} />)}</colgroup>
      <thead><tr><th scope="col">Cases</th>{versions.map(v => <th scope="col" key={v.version_id} title={v.version_id}>
        {v.snapshot_id ? <button className="hl-case-version-link" type="button" title={versionLabel(v)} onClick={() => openSnapshot(v.snapshot_id!)}>{versionLabel(v)}</button> : versionLabel(v)}
        <button type="button" aria-label={`${v.favorite ? "取消星标" : "星标"} ${v.version_id.slice(0, 8)}`}
          aria-pressed={v.favorite} onClick={() => void cases.starVersion(v)}>{v.favorite ? "★" : "☆"}</button>
      </th>)}</tr></thead>
      <tbody key={gridKey}>{cases.data.cases.map(row => <tr key={row.case_id}>
        <th scope="row">
          <label><input type="checkbox" checked={checked.includes(row.case_id)}
            aria-label={`选择 ${row.name} 批测`} onChange={event => setChecked(previous =>
              event.target.checked ? [...previous, row.case_id] : previous.filter(id => id !== row.case_id))} />{row.name}</label>
        </th>
        {versions.map(v => {
          const [attempt, ...history] = cells.get(JSON.stringify([row.case_id, v.version_id])) ?? [];
          const result = attempt?.snapshot_id ? attempt : attempt?.target_node_id && !attempt.snapshot_published
            ? history.find(item => item.snapshot_id && item.case_revision === attempt.case_revision)
            : undefined;
          const sid = result?.snapshot_id ?? null;
          const status = attempt ? attemptLabel(attempt) : "";
          return <td key={v.version_id} title={attempt?.attempt_id} data-case-state={attempt?.state ?? "empty"}>
            <CaseCellPreviews
              key={JSON.stringify([sid, attempt?.state, previewNodes.input, previewNodes.output])}
              workflowId={workflowId} caseId={row.case_id} versionId={v.version_id} snapshotId={sid}
              nodes={previewNodes} scrollRoot={scrollRoot} expanded={expanded} onExpand={setExpanded}
              computeNodesById={computeNodesById}
              header={sid ? <button type="button" className="hl-icon-button hl-button--ghost"
                aria-label={`查看 Run · ${status}`} title={`查看 Run · ${status}`} onClick={() => openSnapshot(sid)}>
                <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.3" aria-hidden="true">
                  <circle cx="8" cy="8" r="5.5" /><path d="M8 4.5v4l2.5 1.5" strokeLinecap="round" />
                </svg>
              </button> : status ? <small>{status}</small> : null}
              details={(attempt?.error || (attempt && String(row.revision) !== attempt.case_revision) || history.length > 0) ?
                <details className="hl-case-cell-details">
                  <summary className="hl-icon-button hl-button--ghost" title="查看运行详情" aria-label="查看运行详情">⋯</summary>
                  <div className="hl-case-cell-message">
                    {attempt?.error && <small>{attempt.error}</small>}
                    {attempt && String(row.revision) !== attempt.case_revision && <small>使用历史 Case 值</small>}
                    {!!history.length && <small>较早尝试（{history.length}）</small>}
                    {history.map(item => <div key={item.attempt_id} title={item.error ?? item.attempt_id}>
                      {item.snapshot_id ? <button type="button" onClick={() => openSnapshot(item.snapshot_id!)}>
                        {attemptLabel(item)} · {item.attempt_id.slice(0, 8)}
                      </button> : `${labels[item.state] ?? item.state} · ${item.attempt_id.slice(0, 8)}`}
                    </div>)}
                  </div>
                </details> : (!sid && !attempt && !previewNodes.input && !previewNodes.output) ? <small>尚未运行</small> : undefined} />
          </td>;
        })}
      </tr>)}</tbody>
    </table></div>
  </dialog>, document.body);
}

function attemptLabel(attempt: Attempt) {
  const rawState = labels[attempt.state] ?? attempt.state;
  const state = attempt.target_node_id ? `单节点${rawState} · ${attempt.target_node_id}` : rawState;
  if (attempt.provenance === "inherited") return `${state} · 整格继承 (${attempt.inherited_nodes})`;
  if (attempt.provenance === "mixed") {
    const label = attempt.state === "done" ? "部分继承" : "已继承";
    return `${state} · ${label} (${attempt.inherited_nodes}) · 执行 (${attempt.executed_nodes})`;
  }
  return attempt.provenance === "executed" ? `${state} · 执行记录` : state;
}

function versionLabel(version: Version) {
  return `${version.favorite ? "★ " : ""}${version.note || new Date(version.created_ts * 1000).toLocaleString()} · ${version.version_id.slice(0, 8)}`;
}
