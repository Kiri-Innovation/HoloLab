import { useEffect, useRef, useState, type ReactNode } from "react";
import { getHandle } from "../api";
import { pLimit } from "../net";
import type { CasePreviewNodes, CasePreviewRole, ComputeNode, HandleInfo } from "../wire";
import { CASE_PREVIEW_LABELS, CASE_PREVIEW_ROLES } from "./casePreviewRoles";
import { OpenArtifactLocationButton } from "./OpenArtifactLocationButton";
import { Preview } from "./previews";
import { PreviewLoadingSkeleton } from "./PreviewPlaceholder";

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

// Visible 3D surfaces share a context budget. Leaving the scroll viewport
// releases a lease, so a large matrix cannot evict the user's WebGL views.
const maxMatrix3DViewers = 4;
let matrix3DViewers = 0;
const waitingMatrix3DViewers = new Set<() => void>();

function useMatrix3DViewer(required: boolean, visible: boolean): boolean {
  const [active, setActive] = useState(false);
  useEffect(() => {
    if (!required || !visible) return;
    let leased = false;
    const take = () => {
      waitingMatrix3DViewers.delete(take);
      matrix3DViewers++;
      leased = true;
      setActive(true);
    };
    if (matrix3DViewers < maxMatrix3DViewers) take();
    else waitingMatrix3DViewers.add(take);
    return () => {
      waitingMatrix3DViewers.delete(take);
      if (!leased) return;
      matrix3DViewers--;
      setActive(false);
      waitingMatrix3DViewers.values().next().value?.();
    };
  }, [required, visible]);
  return visible && (!required || active);
}

const matrix3DTypes = new Set([
  "colmap4d", "colmap-cams", "colmap-points", "colmap-frame", "rig-extrinsics",
  "rig-points4d", "ftgsply", "ply-3dgs", "splatv", "lagsplat", "pi4-output-beautified",
]);

function CasePreviewMedia({ output, arrayed, visible, enlarged }: {
  output: PreviewOutput; arrayed: boolean; visible: boolean; enlarged: boolean;
}) {
  const { handle } = output;
  const viewer = handle.preview?.viewer ?? "";
  const active = useMatrix3DViewer(matrix3DTypes.has(viewer), visible);
  return <div className="hl-case-cell-viewer" data-viewer={viewer} data-enlarged={enlarged || undefined}>
    {active ? <Preview spec={handle.preview ?? undefined} baseUrl={handle.proxy_url}
      storage={handle.storage} handleId={handle.handle_id} tags={handle.tags}
      arrayed={arrayed} dimLabels={handle.dim_labels ?? undefined} absolutePath={handle.absolute_path} matrix /> :
      <PreviewLoadingSkeleton tags={handle.tags} arrayed={arrayed} />}
    {visible && !active && <small>等待可用的 3D 预览资源</small>}
  </div>;
}

export function CaseCellPreviews({
  workflowId, caseId, versionId, snapshotId, nodes, scrollRoot, expanded, onExpand, header, details, computeNodesById,
}: {
  workflowId: string;
  caseId: string;
  versionId: string;
  snapshotId: string | null;
  nodes: CasePreviewNodes;
  scrollRoot: React.RefObject<HTMLDivElement>;
  expanded: string | null;
  onExpand: (value: string | null) => void;
  header: ReactNode;
  details?: ReactNode;
  computeNodesById: Record<string, ComputeNode>;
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
    if (!snapshotId || (!input && !output)) return;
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

  const roles = CASE_PREVIEW_ROLES.filter(role => nodes[role]);
  const previews = roles.map(role => {
    const result = values?.[role];
    const id = JSON.stringify([caseId, versionId, snapshotId, role]);
    const output = result && typeof result !== "string" ? result : undefined;
    const handle = output?.handle;
    const arrayed = Boolean(output?.arrayed || handle?.dim_labels?.length || handle?.dim_sizes?.length);
    const previewable = Boolean(handle && supportsPreview(handle));
    const entry = handle?.preview?.entry;
    const embedded = previewable && (!entry ||
      /^\/api\/types\/(colmap4d-images|colmap-single-cam|pi4-output-beautified)\/assets\/(viewer|index)\.html(?:\?|$)/.test(entry));
    const enlarged = expanded === id;
    const label = CASE_PREVIEW_LABELS[role];
    const provenance = output?.source_snapshot_id ? `继承自 ${output.source_snapshot_id}` : undefined;
    const metadata = handle ? metadataLabel(handle, arrayed) : undefined;
    const description = [label, output?.port, metadata, provenance].filter(Boolean).join(" · ");
    const node = handle ? computeNodesById[handle.node_id] : undefined;
    const path = handle?.absolute_path;
    const directory = path && handle.storage === "file" ? path.slice(0, path.lastIndexOf("/")) || "/" : path;
    const empty = !snapshotId ? "暂无结果" : failed ? "无法读取该格位的结果"
      : typeof result === "string" ? result : "等待加载元数据";
    return {
      controls: <div className="hl-case-role-controls" key={role}>
        <span className={handle ? "hl-case-preview-metadata" : undefined} title={description} aria-label={description}>
          {roles.length === 1 ? label : role === "input" ? "输入" : "输出"}{provenance ? " · 继承" : ""}
        </span>
        {embedded && handle?.preview?.viewer !== "text" && <button type="button"
          className="hl-icon-button hl-button--ghost" aria-expanded={enlarged}
          aria-label={`${enlarged ? "恢复" : "放大"}${label}大小`}
          title={enlarged ? "恢复大小" : "放大预览"} onClick={() => onExpand(enlarged ? null : id)}>
          <svg aria-hidden="true" width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round">
            <path d={enlarged ? "M2 5h3V2m9 3h-3V2M2 11h3v3m9-3h-3v3" : "M2 5V2h3m9 3V2h-3M2 11v3h3m9-3v3h-3"} />
          </svg>
        </button>}
        {directory && node?.flops_executor_id?.trim() &&
          <OpenArtifactLocationButton path={directory} computeNode={node} />}
      </div>,
      body: <section key={role} aria-label={label} className="hl-case-cell-preview">
        {embedded && output ? <CasePreviewMedia output={output} arrayed={arrayed} visible={visible} enlarged={enlarged} /> :
          <small className="hl-case-cell-message">{output
            ? previewable ? "此类型的自定义 viewer 无法在矩阵中安全自动嵌入，请在对应 Run 查看。" : "没有可预览的输出"
            : empty}</small>}
      </section>,
    };
  });

  return <div className="hl-case-cell-previews" ref={target}>
    {(header || previews.length > 0 || details) && <div className="hl-case-cell-header">
      {header}{previews.map(item => item.controls)}{details}
    </div>}
    {previews.map(item => item.body)}
  </div>;
}
