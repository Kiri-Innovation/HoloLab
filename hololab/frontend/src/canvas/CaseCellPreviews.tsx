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
  const response = await fetch(url, { signal: AbortSignal.any([signal, AbortSignal.timeout(15000)]) });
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
    let fallback: PreviewOutput | undefined;
    let lookupFailed = false;
    for (const [port, id] of Object.entries(attribution.outputs)) {
      signal.throwIfAborted();
      const handle = await getHandle(id).catch(() => null);
      if (!handle) {
        lookupFailed = true;
        continue;
      }
      if (handle.deleted_ts != null) continue;
      const output = { ...attribution, port, handle };
      if (supportsPreview(handle)) {
        values[role] = output;
        break;
      }
      fallback ??= output;
    }
    values[role] ??= fallback ?? (lookupFailed ? "无法读取产物元数据" : "没有可用产物");
  }
  return values;
});

function supportsPreview(handle: HandleInfo): boolean {
  return Boolean(handle.preview && (handle.preview.entry || handle.preview.viewer !== "unregistered"));
}

function metadataLabel(handle: HandleInfo, arrayed: boolean): string {
  const labels = handle.dim_labels ?? [];
  const sizes = handle.dim_sizes ?? [];
  const dimensions = Array.from({ length: Math.max(labels.length, sizes.length, Number(arrayed)) }, (_, i) => {
    const axis = labels[i] || `维度 ${i + 1}`;
    return `${axis}: ${sizes[i] ?? "?"}`;
  });
  return [handle.tags.join(" / ") || (handle.storage === "dir" ? "目录" : "文件"), ...dimensions].join(" · ");
}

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
    if (!snapshotId) return;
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
  }, [workflowId, caseId, versionId, snapshotId, input, output]);

  return <div className="hl-case-cell-previews" ref={target}>
    {CASE_PREVIEW_ROLES.filter(role => nodes[role]).map(role => {
      const result = values?.[role];
      const id = JSON.stringify([caseId, versionId, snapshotId, role]);
      const arrayed = result && typeof result !== "string" &&
        (result.arrayed || Boolean(result.handle.dim_labels?.length || result.handle.dim_sizes?.length));
      const handle = result && typeof result !== "string" ? result.handle : null;
      const viewer = handle?.preview?.viewer;
      const previewable = handle !== null && supportsPreview(handle);
      const inline = handle?.storage === "file" && !arrayed && !handle.preview?.entry &&
        handle.size_bytes != null && (
          (viewer === "image" && handle.size_bytes <= 4 * 1024 * 1024) ||
          (viewer === "text" && handle.size_bytes <= 64 * 1024)
        );
      const empty = !snapshotId ? "暂无结果" : failed ? "无法读取该格位的结果"
        : typeof result === "string" ? result : "等待加载元数据";
      return <div className="hl-case-cell-preview" key={role}>
        <strong>{CASE_PREVIEW_LABELS[role]}</strong>
        {result && typeof result !== "string" ? <>
          <small title={result.source_snapshot_id ?? undefined}>
            {result.port}{result.source_snapshot_id ? ` · 继承自 ${result.source_snapshot_id.slice(0, 8)}` : ""}
          </small>
          <small className="hl-case-preview-metadata">{metadataLabel(result.handle, Boolean(arrayed))}</small>
          {!previewable && <small>没有可预览的输出</small>}
          {previewable && !inline && <button type="button" aria-expanded={expanded === id}
            aria-label={`${expanded === id ? "收起" : "打开"}${CASE_PREVIEW_LABELS[role]}`}
            onClick={() => onExpand(expanded === id ? null : id)}>
            {expanded === id ? "收起预览" : "打开预览"}
          </button>}
          {previewable && visible && (inline || expanded === id) && <div className="hl-case-cell-viewer" data-viewer={viewer}>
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
