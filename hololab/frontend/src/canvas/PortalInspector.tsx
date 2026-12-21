import { useEffect, useState } from "react";
import type { Edge, Node } from "@xyflow/react";
import type { AlgorithmNodeData } from "./AlgorithmNode";
import { NodeCommentField } from "./NodeCommentBanner";
import { effectiveOutputType, formatTypeLabelLong, type EdgeTypeCtx } from "./edgeLabels";
import {
  PORTAL_ID_PARAM,
  isPortalInNodeData,
  portalSourceIdFromParams,
  referencingPortalOutputs,
} from "./portals";

export interface PortalInspectorProps {
  node: Node<Record<string, unknown>>;
  nodes: readonly Node<Record<string, unknown>>[];
  edges: readonly Edge[];
  edgeTypeCtx: EdgeTypeCtx;
  readOnly?: boolean;
  onRenamePortalIn?: (oldId: string, newId: string) => { ok: boolean; error?: string };
  onCreatePortalOutput?: (portalInId: string) => void;
  onDeletePortalOutput?: (outputNode: Node<Record<string, unknown>>) => void;
  onParamsChange?: (nodeId: string, patch: Record<string, unknown>) => void;
  onCommentChange?: (comment: string | null) => void;
  onFocusNode?: (nodeId: string) => void;
}

const SECTION_LABEL: React.CSSProperties = {
  fontSize: 10,
  fontWeight: 600,
  letterSpacing: "0.06em",
  textTransform: "uppercase",
  color: "var(--text-subtle)",
  marginBottom: 6,
};

const ROW_CARD: React.CSSProperties = {
  display: "flex",
  alignItems: "center",
  justifyContent: "space-between",
  gap: 8,
  padding: "6px 8px",
  borderRadius: "var(--radius-sm)",
  background: "var(--surface-2)",
  border: "1px solid var(--border-subtle)",
  fontSize: "var(--fs-xs)",
};

export function PortalInspector({
  node,
  nodes,
  edges,
  edgeTypeCtx,
  readOnly = false,
  onRenamePortalIn,
  onCreatePortalOutput,
  onDeletePortalOutput,
  onParamsChange,
  onCommentChange,
  onFocusNode,
}: PortalInspectorProps) {
  const data = node.data as AlgorithmNodeData;
  const isIn = isPortalInNodeData(data);
  const [draftId, setDraftId] = useState(node.id);
  const [renameError, setRenameError] = useState<string | null>(null);
  const [renameSaved, setRenameSaved] = useState(false);

  useEffect(() => {
    setDraftId(node.id);
    setRenameError(null);
    setRenameSaved(false);
  }, [node.id]);

  if (isIn) {
    const linkedOutputs = referencingPortalOutputs(nodes, node.id);
    const inbound = edges.find((e) => e.target === node.id && (e.targetHandle ?? "") === "in") ?? null;
    const resolvedType = inbound
      ? effectiveOutputType(inbound.source, inbound.sourceHandle ?? "", edgeTypeCtx)
      : null;

    const handleRename = () => {
      if (readOnly || !onRenamePortalIn) return;
      const next = draftId.trim();
      const res = onRenamePortalIn(node.id, next);
      if (res.ok) {
        setRenameError(null);
        setRenameSaved(true);
      } else {
        setRenameError(res.error ?? "修改节点 ID 失败");
        setRenameSaved(false);
      }
    };

    return (
      <div
        className="hl-node-inspector"
        data-hl-portal-inspector="in"
        style={{
          padding: "14px",
          height: "auto",
          fontSize: "var(--fs-sm)",
          color: "var(--text-body)",
          display: "flex",
          flexDirection: "column",
          gap: 14,
          boxSizing: "border-box",
          minHeight: "100%",
        }}
      >
        <section className="hl-inspector-summary" aria-label="Portal input overview">
          <div style={{ display: "flex", alignItems: "baseline", gap: 8 }}>
            <div style={{ fontSize: "var(--fs-lg)", fontWeight: 600, color: "var(--text)", fontFamily: "var(--font-mono)" }}>
              {node.id}
            </div>
            <div style={{ fontFamily: "var(--font-mono)", fontSize: "var(--fs-xs)", color: "var(--text-muted)" }}>
              portal-in
            </div>
          </div>
          <p style={{ margin: "6px 0 0", fontSize: "var(--fs-xs)", color: "var(--text-muted)", lineHeight: 1.45 }}>
            连线传送门入口：语义等价直连，不派发 Job、不复制产物、不要求执行环境。
          </p>
        </section>

        <section aria-label="Portal node ID">
          <div style={SECTION_LABEL}>真实节点 ID</div>
          {readOnly ? (
            <div style={{ fontFamily: "var(--font-mono)", fontSize: "var(--fs-xs)", color: "var(--text)" }}>
              {node.id}
            </div>
          ) : (
            <>
              <div style={{ display: "flex", gap: 6 }}>
                <input
                  data-hl-inspector-portal-id-input=""
                  aria-label="入口真实节点 ID"
                  value={draftId}
                  onChange={(e) => {
                    setDraftId(e.target.value);
                    setRenameError(null);
                    setRenameSaved(false);
                  }}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      handleRename();
                    }
                  }}
                  style={{
                    flex: 1,
                    minWidth: 0,
                    fontFamily: "var(--font-mono)",
                    fontSize: "var(--fs-xs)",
                    padding: "5px 8px",
                    borderRadius: "var(--radius-sm)",
                    border: `1px solid ${renameError ? "var(--status-failed)" : "var(--border-strong)"}`,
                    background: "var(--surface-1)",
                    color: "var(--text)",
                  }}
                />
                <button
                  type="button"
                  data-hl-inspector-portal-id-save=""
                  className="hl-button"
                  disabled={draftId.trim() === node.id}
                  onClick={handleRename}
                >
                  应用
                </button>
              </div>
              {renameError && (
                <div role="alert" data-hl-inspector-portal-rename-error="" style={{ marginTop: 4, fontSize: "var(--fs-xs)", color: "var(--status-failed)" }}>
                  {renameError}
                </div>
              )}
              {renameSaved && !renameError && (
                <div style={{ marginTop: 4, fontSize: "var(--fs-xs)", color: "var(--status-done)" }}>
                  已原子更新节点 ID 及所有关联引用。
                </div>
              )}
              <div style={{ marginTop: 4, fontSize: 11, color: "var(--text-subtle)", lineHeight: 1.4 }}>
                直接修改节点自身 ID（非别名），同步更新当前草稿连线与所有引用它的出口，不改动历史快照。
              </div>
            </>
          )}
        </section>

        <section aria-label="Portal upstream">
          <div style={SECTION_LABEL}>上游来源</div>
          {inbound ? (
            <div style={ROW_CARD}>
              <div style={{ minWidth: 0 }}>
                <div style={{ fontFamily: "var(--font-mono)", color: "var(--text)", overflow: "hidden", textOverflow: "ellipsis" }}>
                  {inbound.source}.{inbound.sourceHandle}
                </div>
                {resolvedType && resolvedType.tags.length > 0 && (
                  <div style={{ fontFamily: "var(--font-mono)", fontSize: 11, color: "var(--text-muted)", marginTop: 2 }}>
                    {formatTypeLabelLong(resolvedType)}
                  </div>
                )}
              </div>
              {onFocusNode && (
                <button type="button" className="hl-button hl-button--ghost" onClick={() => onFocusNode(inbound.source)}>
                  定位
                </button>
              )}
            </div>
          ) : (
            <div style={{ fontSize: "var(--fs-xs)", color: "var(--text-subtle)" }}>
              尚未连接上游输出（草稿允许未接，运行前需接入有效输出）。
            </div>
          )}
        </section>

        <section aria-label="Linked portal outputs">
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 6 }}>
            <div style={{ ...SECTION_LABEL, marginBottom: 0 }}>关联出口（{linkedOutputs.length}）</div>
            {!readOnly && onCreatePortalOutput && (
              <button
                type="button"
                data-hl-inspector-create-output=""
                className="hl-button"
                onClick={() => onCreatePortalOutput(node.id)}
              >
                + 创建出口
              </button>
            )}
          </div>
          {linkedOutputs.length === 0 ? (
            <div style={{ fontSize: "var(--fs-xs)", color: "var(--text-subtle)" }}>
              暂无出口引用此入口。点击「+ 创建出口」可新增独立出口并拖到远处。
            </div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
              {linkedOutputs.map((outNode) => {
                const outCount = edges.filter((e) => e.source === outNode.id).length;
                return (
                  <div key={outNode.id} style={ROW_CARD} data-hl-inspector-linked-output={outNode.id}>
                    <div style={{ minWidth: 0 }}>
                      <div style={{ fontFamily: "var(--font-mono)", color: "var(--text)", overflow: "hidden", textOverflow: "ellipsis" }}>
                        {outNode.id}
                      </div>
                      <div style={{ fontSize: 11, color: "var(--text-subtle)" }}>
                        {outCount > 0 ? `已连 ${outCount} 个下游` : "未连下游"}
                      </div>
                    </div>
                    <div style={{ display: "flex", gap: 4, flexShrink: 0 }}>
                      {onFocusNode && (
                        <button
                          type="button"
                          className="hl-button hl-button--ghost"
                          onClick={() => onFocusNode(outNode.id)}
                        >
                          定位
                        </button>
                      )}
                      {!readOnly && onDeletePortalOutput && (
                        <button
                          type="button"
                          data-hl-inspector-delete-output={outNode.id}
                          className="hl-button hl-button--ghost"
                          style={{ color: "var(--status-failed)" }}
                          onClick={() => onDeletePortalOutput(outNode)}
                        >
                          删除
                        </button>
                      )}
                    </div>
                  </div>
                );
              })}
              <div style={{ fontSize: 11, color: "var(--text-subtle)", lineHeight: 1.4 }}>
                此入口仍有 {linkedOutputs.length} 个关联出口；删除入口前会提示确认，绝不静默级联删除出口。
              </div>
            </div>
          )}
        </section>

        {!readOnly && onCommentChange && (
          <NodeCommentField
            value={(data.comment as string | null | undefined) ?? ""}
            onChange={onCommentChange}
          />
        )}
      </div>
    );
  }

  // portal-out inspector
  const portalId = portalSourceIdFromParams(data.params) ?? "";
  const portalInNodes = nodes.filter((n) => isPortalInNodeData(n.data as AlgorithmNodeData));
  const linkedIn = portalInNodes.find((n) => n.id === portalId) ?? null;
  const invalidRef = Boolean(portalId) && !linkedIn;
  const resolvedType = effectiveOutputType(node.id, "out", edgeTypeCtx);
  const hasConcreteType = resolvedType.tags.length > 0 && !resolvedType.tags.includes("any");
  const downstreamEdges = edges.filter((e) => e.source === node.id);

  return (
    <div
      className="hl-node-inspector"
      data-hl-portal-inspector="out"
      style={{
        padding: "14px",
        height: "auto",
        fontSize: "var(--fs-sm)",
        color: "var(--text-body)",
        display: "flex",
        flexDirection: "column",
        gap: 14,
        boxSizing: "border-box",
        minHeight: "100%",
      }}
    >
      <section className="hl-inspector-summary" aria-label="Portal output overview">
        <div style={{ display: "flex", alignItems: "baseline", gap: 8 }}>
          <div style={{ fontSize: "var(--fs-lg)", fontWeight: 600, color: "var(--text)", fontFamily: "var(--font-mono)" }}>
            {node.id}
          </div>
          <div style={{ fontFamily: "var(--font-mono)", fontSize: "var(--fs-xs)", color: "var(--text-muted)" }}>
            portal-out
          </div>
        </div>
        <p style={{ margin: "6px 0 0", fontSize: "var(--fs-xs)", color: "var(--text-muted)", lineHeight: 1.45 }}>
          独立传送门出口：可单独选入口、移动或删除，不影响同入口的其他出口。
        </p>
      </section>

      <section aria-label="Referenced portal input">
        <div style={SECTION_LABEL}>引用入口节点</div>
        <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
          {readOnly ? (
            <div style={{ fontFamily: "var(--font-mono)", fontSize: "var(--fs-xs)", color: invalidRef ? "var(--status-failed)" : "var(--text)", flex: 1 }}>
              {portalId || "未选择入口"}
            </div>
          ) : (
            <select
              data-hl-inspector-portal-select=""
              aria-label="选择引用的传送门入口"
              value={portalId}
              onChange={(e) => onParamsChange?.(node.id, { [PORTAL_ID_PARAM]: e.target.value })}
              style={{
                flex: 1,
                minWidth: 0,
                fontFamily: "var(--font-mono)",
                fontSize: "var(--fs-xs)",
                padding: "5px 8px",
                borderRadius: "var(--radius-sm)",
                border: `1px solid ${invalidRef ? "var(--status-failed)" : "var(--border-strong)"}`,
                background: "var(--surface-1)",
                color: invalidRef ? "var(--status-failed)" : "var(--text)",
              }}
            >
              <option value="">— 选择入口 —</option>
              {invalidRef && <option value={portalId}>{portalId}（不存在）</option>}
              {portalInNodes.map((inNode) => (
                <option key={inNode.id} value={inNode.id}>
                  {inNode.id}
                </option>
              ))}
            </select>
          )}
          {linkedIn && onFocusNode && (
            <button type="button" className="hl-button" onClick={() => onFocusNode(linkedIn.id)}>
              定位入口
            </button>
          )}
        </div>
        {invalidRef && (
          <div role="alert" style={{ marginTop: 4, fontSize: "var(--fs-xs)", color: "var(--status-failed)" }}>
            引用的入口节点「{portalId}」不存在，请重新选择有效入口。
          </div>
        )}
      </section>

      <section aria-label="Portal resolved type">
        <div style={SECTION_LABEL}>透传类型</div>
        <div style={{ fontFamily: "var(--font-mono)", fontSize: "var(--fs-xs)", color: hasConcreteType ? "var(--text)" : "var(--text-subtle)" }}>
          {hasConcreteType ? formatTypeLabelLong(resolvedType) : portalId ? "入口未连接上游输出" : "未选择入口"}
        </div>
      </section>

      <section aria-label="Portal downstream">
        <div style={SECTION_LABEL}>下游连接（{downstreamEdges.length}）</div>
        {downstreamEdges.length === 0 ? (
          <div style={{ fontSize: "var(--fs-xs)", color: "var(--text-subtle)" }}>暂未连接下游输入。</div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
            {downstreamEdges.map((edge) => (
              <div key={edge.id} style={ROW_CARD}>
                <span style={{ fontFamily: "var(--font-mono)", color: "var(--text)", overflow: "hidden", textOverflow: "ellipsis" }}>
                  {edge.target}.{edge.targetHandle}
                </span>
                {onFocusNode && (
                  <button type="button" className="hl-button hl-button--ghost" onClick={() => onFocusNode(edge.target)}>
                    定位
                  </button>
                )}
              </div>
            ))}
          </div>
        )}
      </section>

      {!readOnly && onCommentChange && (
        <NodeCommentField
          value={(data.comment as string | null | undefined) ?? ""}
          onChange={onCommentChange}
        />
      )}
    </div>
  );
}
