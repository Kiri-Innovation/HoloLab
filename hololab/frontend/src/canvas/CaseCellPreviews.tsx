import { useEffect, useRef, useState } from "react";
import { getHandle } from "../api";
import { pLimit } from "../net";
import type { CasePreviewNodes, CasePreviewRole, HandleInfo } from "../wire";
import { CASE_PREVIEW_LABELS, CASE_PREVIEW_ROLES } from "./casePreviewRoles";
import { Preview } from "./previews";

type AttributedOutput = {
  job_id: string;
  source_snapshot_id: string | null;
  arrayed: boolean;
  outputs: Record<string, string>;
};
type PreviewOutput = Pick<AttributedOutput, "source_snapshot_id" | "arrayed"> & {
  port: string;
  handle: HandleInfo;
};
type PreviewValues = Partial<Record<CasePreviewRole, PreviewOutput | string>>;

const loadCell = pLimit(3, async (url: string, signal: AbortSignal): Promise<PreviewValues> => {
  signal.throwIfAborted();
  const response = await fetch(url, { signal });
  if (!response.ok) throw new Error(String(response.status));
  const results = await response.json() as Partial<Record<CasePreviewRole, AttributedOutput | null>>;
  const values: PreviewValues = {};
  for (const role of CASE_PREVIEW_ROLES) {
    if (!(role in results)) continue;
    const attribution = results[role];
    if (!attribution) {
      values[role] = "该快照没有此节点的已完成结果";
      continue;
    }
    values[role] = Object.keys(attribution.outputs).length ? "没有可预览的输出" : "没有可用产物";
    for (const [port, id] of Object.entries(attribution.outputs)) {
      signal.throwIfAborted();
      const handle = await getHandle(id).catch(() => null);
      if (handle?.preview && handle.deleted_ts == null) {
        values[role] = { ...attribution, port, handle };
        break;
      }
    }
  }
  return values;
});

export function CaseCellPreviews({
  workflowId, caseId, versionId, snapshotId, nodes, scrollRoot, expanded, onExpand,
}: {
  workflowId: string;
  caseId: string;
  versionId: string;
  snapshotId: string | null;
  nodes: CasePreviewNodes;
  scrollRoot: React.RefObject<HTMLDivElement>;
  expanded: string | null;
  onExpand: (value: string | null) => void;
}) {
  const target = useRef<HTMLDivElement>(null);
  const [visible, setVisible] = useState(false);
  const [values, setValues] = useState<PreviewValues>();
  const [failed, setFailed] = useState(false);
  const { input, output } = nodes;
  useEffect(() => {
    if (!target.current || !snapshotId) return;
    const observer = new IntersectionObserver(([entry]) => setVisible(entry.isIntersecting), {
      root: scrollRoot.current,
    });
    observer.observe(target.current);
    return () => observer.disconnect();
  }, [scrollRoot, snapshotId]);

  useEffect(() => {
    if (!visible || !snapshotId || values || failed) return;
    const query = new URLSearchParams({ case_id: caseId, version_id: versionId });
    if (input) query.set("input_node", input);
    if (output) query.set("output_node", output);
    const url = `/api/workflows/${encodeURIComponent(workflowId)}/cases/previews/${encodeURIComponent(snapshotId)}?${query}`;
    const controller = new AbortController();
    void loadCell(url, controller.signal).then(result => {
      if (!controller.signal.aborted) setValues(result);
    }, () => {
      if (!controller.signal.aborted) setFailed(true);
    });
    return () => controller.abort();
  }, [visible, workflowId, caseId, versionId, snapshotId, input, output, values, failed]);

  return <div className="hl-case-cell-previews" ref={target}>
    {CASE_PREVIEW_ROLES.filter(role => nodes[role]).map(role => {
      const result = values?.[role];
      const id = JSON.stringify([caseId, versionId, snapshotId, role]);
      const arrayed = result && typeof result !== "string" &&
        (result.arrayed || Boolean(result.handle.dim_labels?.length || result.handle.dim_sizes?.length));
      const handle = result && typeof result !== "string" ? result.handle : null;
      const viewer = handle?.preview?.viewer;
      const inline = handle?.storage === "file" && !arrayed && !handle.preview?.entry &&
        handle.size_bytes != null && (
          (viewer === "image" && handle.size_bytes <= 4 * 1024 * 1024) ||
          (viewer === "text" && handle.size_bytes <= 64 * 1024)
        );
      const empty = !snapshotId ? "暂无结果" : failed ? "无法读取该格位的结果"
        : typeof result === "string" ? result : "等待加载";
      return <div className="hl-case-cell-preview" key={role}>
        <strong>{CASE_PREVIEW_LABELS[role]}</strong>
        {result && typeof result !== "string" ? <>
          <small title={result.source_snapshot_id ?? undefined}>
            {result.port}{result.source_snapshot_id ? ` · 继承自 ${result.source_snapshot_id.slice(0, 8)}` : ""}
          </small>
          {!inline && <button type="button" aria-expanded={expanded === id}
            aria-label={`${expanded === id ? "收起" : "打开"}${CASE_PREVIEW_LABELS[role]}`}
            onClick={() => onExpand(expanded === id ? null : id)}>
            {expanded === id ? "收起预览" : "打开预览"}
          </button>}
          {visible && (inline || expanded === id) && <div className="hl-case-cell-viewer" data-viewer={viewer}>
            <Preview spec={result.handle.preview ?? undefined} baseUrl={result.handle.proxy_url}
              storage={result.handle.storage} handleId={result.handle.handle_id} tags={result.handle.tags}
              arrayed={Boolean(arrayed)} dimLabels={result.handle.dim_labels ?? undefined}
              absolutePath={result.handle.absolute_path} />
          </div>}
        </> : <small>{empty}</small>}
      </div>;
    })}
  </div>;
}
