import { NodeCardHeader } from "./NodeCardHeader";
import { NodeCommentBanner } from "./NodeCommentBanner";
import { Handle, Position, type NodeProps } from "@xyflow/react";
import { Preview } from "./previews";
import type { PreviewTarget } from "./AlgorithmNode";
import { useCanvasContext } from "./CanvasContext";
import { PreviewLoadPriorityContext } from "./previewLoadOrder";

export interface ViewNodeData extends Record<string, unknown> {
  kind: "view";
  title?: string | null;
  comment?: string | null;
  target?: PreviewTarget | null;
}

/** A non-executing canvas sticker for observing exactly one upstream handle. */
export function ViewNode({ id, data, selected }: NodeProps) {
  const d = data as ViewNodeData;
  const { previewLoadRankByNodeId, casePreviewNodes } = useCanvasContext();
  const previewLoadPriority = previewLoadRankByNodeId?.get(id) ?? 0;
  const target = d.target ?? null;
  const title = d.title?.trim();
  const displayTitle = !title || title === "视图" || title === "视图贴纸" ? "visualize" : title;
  const previewBadges = (casePreviewNodes?.input === id || casePreviewNodes?.output === id) && (
    <div className="hl-case-preview-badges">
      {casePreviewNodes.input === id && <span>输入预览</span>}
      {casePreviewNodes.output === id && <span>输出预览</span>}
    </div>
  );
  return (
    <div style={{ position: "relative", width: 300 }}>
      <NodeCommentBanner comment={d.comment} />
      <div
        className="hololab-node"
        data-hl-view-node={id}
        style={{
          width: 300,
          minHeight: 124,
          background: "var(--surface-2)",
          border: `1px solid ${selected ? "var(--accent)" : "var(--border-strong)"}`,
          borderRadius: "var(--radius-md)",
          boxShadow: "var(--rf-node-shadow)",
          fontFamily: "var(--font-sans)",
          color: "var(--text-body)",
          position: "relative",
          transition: "width 120ms ease-out, box-shadow var(--dur-fast) var(--ease)",
          overflow: "hidden",
        }}
      >
      <Handle
        type="target"
        position={Position.Left}
        id="in"
        style={{
          background: "var(--text-muted)",
          borderRadius: "var(--radius-sm)",
        }}
      />
      <div className="hl-view-drag-handle">
        <NodeCardHeader id={id} name={displayTitle} subtitle="view"
          status={{ tone: !target ? 'neutral' : target.deleted ? 'error' : 'success',
            conclusion: !target ? '未连接产物' : target.deleted ? '产物已被清理' : '产物可查看',
            reason: '此节点仅查看上游产物，不创建任务。', action: '连接上游产物后查看。' }} />
      </div>
      <div className="nodrag" style={{ padding: "var(--space-2) var(--space-3)", fontSize: "var(--fs-xs)" }}>
        {!target ? (
          <span style={{ color: "var(--text-muted)" }}>连接一个产物以查看；不会创建任务或产物。</span>
        ) : target.deleted ? (
          <span style={{ color: "var(--error)" }}>产物已被清理</span>
        ) : (
          <PreviewLoadPriorityContext.Provider value={previewLoadPriority}>
            <Preview
              spec={target.preview ?? undefined}
              baseUrl={target.proxy_url}
              storage={target.storage}
              handleId={target.handle_id}
              absolutePath={target.absolute_path}
              tags={target.tags}
              arrayed={Boolean(target.dim_labels?.length)}
              dimLabels={target.dim_labels ?? undefined}
            />
          </PreviewLoadPriorityContext.Provider>
        )}
      </div>
      </div>
      {previewBadges}
    </div>
  );
}
