import { useEffect, useMemo, useRef, useState } from "react";
import { Position, useEdges, useNodes, type NodeProps } from "@xyflow/react";
import type { AlgorithmNodeData } from "./AlgorithmNode";
import { useCanvasContext } from "./CanvasContext";
import { NodeCommentBanner } from "./NodeCommentBanner";
import { PortHandle } from "./PortHandle";
import { effectiveOutputType, formatTypeLabel } from "./edgeLabels";
import { assemblyFields } from "./assembly";
import { constantFields } from "./constants";
import { ifFields } from "./conditional";
import {
  PORTAL_ID_PARAM,
  isPortalInNodeData,
  portalFields,
  portalSourceIdFromParams,
} from "./portals";
import { NODE_CARD_BORDER } from "./previewDimensions";
import { firstTagColour } from "../tags";
import type { GraphNode } from "../wire";

const PORTAL_WIDTH = 204;
const PORTAL_ROW_HEIGHT = 36;

const DOT: React.CSSProperties = {
  borderRadius: "var(--radius-pill)",
};

function buildGraphNodes(nodes: ReturnType<typeof useNodes>): GraphNode[] {
  return nodes.flatMap((n) => {
    const nd = n.data as AlgorithmNodeData;
    if (!nd?.pack) return [];
    return [
      {
        id: n.id,
        ...assemblyFields(nd.assembly),
        ...constantFields(nd.pack.name),
        ...ifFields(nd.pack.name),
        ...portalFields(nd.pack.name),
        algorithm_name: nd.pack.name,
        algorithm_version: nd.pack.version,
        position: n.position,
        params: nd.params ?? {},
        param_bindings: nd.param_bindings,
        assigned_node_id: nd.assigned_node_id,
        arrayed_toggle: nd.arrayed_toggle,
        conditional: nd.conditionalDecision ?? undefined,
      } as GraphNode,
    ];
  });
}

function buildCatalogByKey(nodes: ReturnType<typeof useNodes>) {
  return new Map(
    nodes.flatMap((n) => {
      const nd = n.data as AlgorithmNodeData;
      return nd?.pack ? [[`${nd.pack.name}@${nd.pack.version}`, nd.pack] as const] : [];
    }),
  );
}

function PortalInIcon() {
  return (
    <svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M2.5 8h7" />
      <path d="M6.8 5.2 9.8 8l-3 2.8" />
      <path d="M10.5 3.2A4.8 4.8 0 1 1 10.5 12.8" />
    </svg>
  );
}

function PortalOutIcon() {
  return (
    <svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M5.5 3.2A4.8 4.8 0 1 0 5.5 12.8" />
      <path d="M6.5 8h7" />
      <path d="M10.8 5.2 13.8 8l-3 2.8" />
    </svg>
  );
}

function PlusIcon() {
  return (
    <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" aria-hidden="true">
      <path d="M8 3.2v9.6M3.2 8h9.6" />
    </svg>
  );
}

function LocateIcon() {
  return (
    <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <circle cx="8" cy="8" r="3.2" />
      <path d="M8 1.8v2.2M8 12v2.2M1.8 8H4M12 8h2.2" />
    </svg>
  );
}

function ErrorBadgeIcon({ message }: { message: string }) {
  return (
    <span
      role="alert"
      data-hl-portal-error=""
      aria-label={message}
      title={message}
      data-tooltip={message}
      style={{
        display: "inline-grid",
        placeItems: "center",
        width: 16,
        height: 16,
        flexShrink: 0,
        color: "var(--status-failed)",
      }}
    >
      <svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <circle cx="8" cy="8" r="6" />
        <path d="M8 4.8v3.6" />
        <circle cx="8" cy="11.2" r="0.6" fill="currentColor" stroke="none" />
      </svg>
    </span>
  );
}

export function PortalNode(props: NodeProps) {
  const data = props.data as AlgorithmNodeData;
  if (isPortalInNodeData(data)) return <PortalInNode {...props} />;
  return <PortalOutNode {...props} />;
}

function PortalInNode({ id, data, selected }: NodeProps) {
  const d = data as AlgorithmNodeData;
  const { onRenamePortalIn, onCreatePortalOutput } = useCanvasContext();
  const nodes = useNodes();
  const edges = useEdges();

  const [editingId, setEditingId] = useState(false);
  const [draftId, setDraftId] = useState(id);
  const [renameError, setRenameError] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    setDraftId(id);
    setRenameError(null);
  }, [id]);

  useEffect(() => {
    if (editingId) {
      inputRef.current?.focus();
      inputRef.current?.select();
    }
  }, [editingId]);

  const inboundEdge = useMemo(
    () => edges.find((e) => e.target === id && (e.targetHandle ?? "") === "in") ?? null,
    [edges, id],
  );

  const resolvedType = useMemo(() => {
    if (!inboundEdge) return null;
    const graphNodes = buildGraphNodes(nodes);
    const catalogByKey = buildCatalogByKey(nodes);
    return effectiveOutputType(inboundEdge.source, inboundEdge.sourceHandle ?? "", {
      nodes: graphNodes,
      edges: edges.map((e) => ({
        ...e,
        sourceHandle: e.sourceHandle ?? "",
        targetHandle: e.targetHandle ?? "",
      })),
      catalogByKey,
    });
  }, [inboundEdge, nodes, edges]);

  const tagColour = resolvedType?.tags.length
    ? firstTagColour(resolvedType.tags)
    : "var(--accent)";
  const typeChip = resolvedType?.tags.length ? formatTypeLabel(resolvedType) : null;
  const inactive = Boolean(d.branchInactive);
  const errorText = d.staleness?.kind === "invalid_edge" ? d.staleness.title : null;
  const hasError = Boolean(errorText || renameError);

  const commitRename = () => {
    if (!onRenamePortalIn) {
      setEditingId(false);
      return;
    }
    const trimmed = draftId.trim();
    if (trimmed === id) {
      setRenameError(null);
      setEditingId(false);
      return;
    }
    const res = onRenamePortalIn(id, trimmed);
    if (res.ok) {
      setRenameError(null);
      setEditingId(false);
    } else {
      setRenameError(res.error ?? "无法修改节点 ID");
    }
  };

  return (
    <div
      className="hololab-node"
      data-hololab-node="algorithm"
      data-graph-node-id={id}
      data-hl-intrinsic="portal-in"
      data-hl-portal-role="in"
      data-hl-branch-inactive={inactive ? "true" : undefined}
      style={{
        width: PORTAL_WIDTH,
        background: "var(--surface-2)",
        border: `${NODE_CARD_BORDER}px solid ${selected ? "var(--accent)" : hasError ? "var(--status-failed)" : "var(--border-strong)"}`,
        borderRadius: "var(--radius-md)",
        boxShadow: "var(--rf-node-shadow)",
        fontFamily: "var(--font-sans)",
        color: "var(--text-body)",
        position: "relative",
        opacity: inactive ? 0.45 : undefined,
        transition: "box-shadow var(--dur-fast) var(--ease), opacity var(--dur-fast) var(--ease)",
      }}
    >
      <NodeCommentBanner comment={d.comment} />

      <div
        data-hl-portal-row=""
        style={{
          position: "relative",
          display: "flex",
          alignItems: "center",
          gap: 5,
          height: PORTAL_ROW_HEIGHT,
          padding: "0 7px 0 11px",
          boxSizing: "border-box",
        }}
      >
        <PortHandle
          nodeId={id}
          declared={{ tags: ["any"], arrayed: false, dimLabels: [] }}
          type="target"
          position={Position.Left}
          id="in"
          style={{
            ...DOT,
            left: -5,
            top: "50%",
            background: inboundEdge ? tagColour : "var(--surface-2)",
          }}
          data-tags="any"
          data-required="0"
        />

        <span
          style={{
            display: "inline-grid",
            placeItems: "center",
            color: hasError ? "var(--status-failed)" : inboundEdge ? tagColour : "var(--text-muted)",
            flexShrink: 0,
          }}
          title={typeChip ? `传送门入口 (portal-in) · ${typeChip}` : "传送门入口 (portal-in) · 未连接"}
        >
          <PortalInIcon />
        </span>

        {editingId && !d.readOnly ? (
          <input
            ref={inputRef}
            className="nodrag"
            data-hl-portal-id-input=""
            aria-label="传送门入口节点 ID"
            value={draftId}
            onChange={(e) => {
              setDraftId(e.target.value);
              if (renameError) setRenameError(null);
            }}
            onKeyDown={(e) => {
              e.stopPropagation();
              if (e.key === "Enter") {
                e.preventDefault();
                commitRename();
              } else if (e.key === "Escape") {
                e.preventDefault();
                setDraftId(id);
                setRenameError(null);
                setEditingId(false);
              }
            }}
            onBlur={commitRename}
            onClick={(e) => e.stopPropagation()}
            style={{
              flex: 1,
              minWidth: 0,
              height: 24,
              boxSizing: "border-box",
              fontFamily: "var(--font-mono)",
              fontSize: "var(--fs-xs)",
              fontWeight: 600,
              color: "var(--text)",
              background: "var(--surface-1)",
              border: `1px solid ${renameError ? "var(--status-failed)" : "var(--accent)"}`,
              borderRadius: "var(--radius-sm)",
              padding: "0 5px",
              outline: "none",
            }}
          />
        ) : (
          <button
            type="button"
            className={d.readOnly ? undefined : "nodrag"}
            data-hl-portal-id-display=""
            title={
              d.readOnly
                ? `传送门入口：${id}${typeChip ? ` · ${typeChip}` : ""}`
                : `点击编辑入口真实节点 ID：${id}${typeChip ? ` · ${typeChip}` : "（未连接）"}`
            }
            onClick={(e) => {
              if (d.readOnly || !onRenamePortalIn) return;
              e.stopPropagation();
              setDraftId(id);
              setEditingId(true);
            }}
            style={{
              flex: 1,
              minWidth: 0,
              height: 24,
              lineHeight: "24px",
              textAlign: "left",
              background: "transparent",
              border: "none",
              padding: "0 2px",
              cursor: d.readOnly ? "default" : "text",
              fontFamily: "var(--font-mono)",
              fontSize: "var(--fs-xs)",
              fontWeight: 600,
              color: "var(--text)",
              whiteSpace: "nowrap",
              overflow: "hidden",
              textOverflow: "ellipsis",
            }}
          >
            {id}
          </button>
        )}

        {errorText && <ErrorBadgeIcon message={errorText} />}

        {!d.readOnly && onCreatePortalOutput && (
          <button
            type="button"
            className="nodrag hl-icon-button hl-button--ghost"
            data-hl-portal-create-output=""
            aria-label="创建传送门出口"
            title="从此入口创建独立传送门出口"
            onClick={(e) => {
              e.stopPropagation();
              onCreatePortalOutput(id);
            }}
            style={{
              width: 22,
              height: 22,
              padding: 0,
              display: "inline-grid",
              placeItems: "center",
              color: "var(--text-muted)",
              flexShrink: 0,
            }}
          >
            <PlusIcon />
          </button>
        )}
      </div>

      {renameError && (
        <div
          role="alert"
          data-hl-portal-rename-error=""
          style={{
            position: "absolute",
            top: "calc(100% + 4px)",
            left: 0,
            right: 0,
            zIndex: 20,
            padding: "4px 8px",
            borderRadius: "var(--radius-sm)",
            background: "var(--surface-2)",
            border: "1px solid var(--status-failed)",
            boxShadow: "var(--shadow-1)",
            color: "var(--status-failed)",
            fontSize: 11,
            lineHeight: 1.35,
          }}
        >
          {renameError}
        </div>
      )}
    </div>
  );
}

function PortalOutNode({ id, data, selected }: NodeProps) {
  const d = data as AlgorithmNodeData;
  const { onParamsChange, onFocusNode } = useCanvasContext();
  const nodes = useNodes();
  const edges = useEdges();

  const portalId = portalSourceIdFromParams(d.params) ?? "";
  const portalInNodes = useMemo(
    () => nodes.filter((n) => isPortalInNodeData(n.data as AlgorithmNodeData)),
    [nodes],
  );
  const linkedInNode = useMemo(
    () => portalInNodes.find((n) => n.id === portalId) ?? null,
    [portalInNodes, portalId],
  );
  const invalidRef = Boolean(portalId) && !linkedInNode;

  const resolvedType = useMemo(() => {
    const graphNodes = buildGraphNodes(nodes);
    const catalogByKey = buildCatalogByKey(nodes);
    return effectiveOutputType(id, "out", {
      nodes: graphNodes,
      edges: edges.map((e) => ({
        ...e,
        sourceHandle: e.sourceHandle ?? "",
        targetHandle: e.targetHandle ?? "",
      })),
      catalogByKey,
    });
  }, [id, nodes, edges, portalId]);

  const hasConcreteType = resolvedType.tags.length > 0 && !resolvedType.tags.includes("any");
  const outTags = hasConcreteType ? resolvedType.tags : ["any"];
  const tagColour = hasConcreteType ? firstTagColour(outTags) : "var(--text-muted)";
  const typeChip = hasConcreteType ? formatTypeLabel(resolvedType) : null;
  const inactive = Boolean(d.branchInactive);

  const errorText = invalidRef
    ? `入口「${portalId}」不存在`
    : d.staleness?.kind === "invalid_edge"
      ? d.staleness.title
      : null;

  const targetTitle = invalidRef
    ? `入口「${portalId}」不存在（出口 ${id}）`
    : portalId
      ? `引用入口：${portalId}${typeChip ? ` · ${typeChip}` : "（入口未接）"}`
      : `未选择传送门入口（出口 ${id}）`;

  return (
    <div
      className="hololab-node"
      data-hololab-node="algorithm"
      data-graph-node-id={id}
      data-hl-intrinsic="portal-out"
      data-hl-portal-role="out"
      data-hl-portal-source={portalId}
      data-hl-portal-valid={invalidRef || !portalId ? "false" : "true"}
      data-hl-branch-inactive={inactive ? "true" : undefined}
      style={{
        width: PORTAL_WIDTH,
        background: "var(--surface-2)",
        border: `${NODE_CARD_BORDER}px solid ${selected ? "var(--accent)" : errorText ? "var(--status-failed)" : "var(--border-strong)"}`,
        borderRadius: "var(--radius-md)",
        boxShadow: "var(--rf-node-shadow)",
        fontFamily: "var(--font-sans)",
        color: "var(--text-body)",
        position: "relative",
        opacity: inactive ? 0.45 : undefined,
        transition: "box-shadow var(--dur-fast) var(--ease), opacity var(--dur-fast) var(--ease)",
      }}
    >
      <NodeCommentBanner comment={d.comment} />

      <div
        data-hl-portal-row=""
        style={{
          position: "relative",
          display: "flex",
          alignItems: "center",
          gap: 5,
          height: PORTAL_ROW_HEIGHT,
          padding: "0 11px 0 9px",
          boxSizing: "border-box",
        }}
      >
        <span
          style={{
            display: "inline-grid",
            placeItems: "center",
            color: errorText ? "var(--status-failed)" : hasConcreteType ? tagColour : "var(--text-muted)",
            flexShrink: 0,
          }}
          title={targetTitle}
        >
          <PortalOutIcon />
        </span>

        {!d.readOnly && onParamsChange ? (
          <select
            className="nodrag"
            data-hl-portal-select=""
            aria-label="选择传送门入口"
            title={targetTitle}
            value={portalId}
            onClick={(e) => e.stopPropagation()}
            onChange={(e) => {
              onParamsChange(id, { [PORTAL_ID_PARAM]: e.target.value });
            }}
            style={{
              flex: 1,
              minWidth: 0,
              width: "100%",
              height: 24,
              boxSizing: "border-box",
              fontFamily: "var(--font-mono)",
              fontSize: "var(--fs-xs)",
              fontWeight: 600,
              color: invalidRef ? "var(--status-failed)" : portalId ? "var(--text)" : "var(--text-subtle)",
              background: "transparent",
              border: "1px solid transparent",
              borderRadius: "var(--radius-sm)",
              padding: "0 2px",
              outline: "none",
              whiteSpace: "nowrap",
              overflow: "hidden",
              textOverflow: "ellipsis",
              cursor: "pointer",
            }}
          >
            <option value="" style={{ background: "var(--surface-2)", color: "var(--text-subtle)" }}>
              未选择入口
            </option>
            {invalidRef && (
              <option value={portalId} style={{ background: "var(--surface-2)", color: "var(--status-failed)" }}>
                {portalId}（不存在）
              </option>
            )}
            {portalInNodes.map((inNode) => (
              <option key={inNode.id} value={inNode.id} style={{ background: "var(--surface-2)", color: "var(--text)" }}>
                {inNode.id}
              </option>
            ))}
          </select>
        ) : (
          <span
            data-hl-portal-source-label=""
            title={targetTitle}
            style={{
              flex: 1,
              minWidth: 0,
              height: 24,
              lineHeight: "24px",
              fontFamily: "var(--font-mono)",
              fontSize: "var(--fs-xs)",
              fontWeight: 600,
              color: invalidRef ? "var(--status-failed)" : portalId ? "var(--text)" : "var(--text-subtle)",
              whiteSpace: "nowrap",
              overflow: "hidden",
              textOverflow: "ellipsis",
            }}
          >
            {portalId || "未选择入口"}
          </span>
        )}

        {errorText && <ErrorBadgeIcon message={errorText} />}

        {linkedInNode && onFocusNode && (
          <button
            type="button"
            className="nodrag hl-icon-button hl-button--ghost"
            data-hl-portal-locate-in=""
            aria-label={`定位到入口 ${linkedInNode.id}`}
            title={`定位到入口 ${linkedInNode.id}`}
            onClick={(e) => {
              e.stopPropagation();
              onFocusNode(linkedInNode.id);
            }}
            style={{
              width: 22,
              height: 22,
              padding: 0,
              display: "inline-grid",
              placeItems: "center",
              color: "var(--text-muted)",
              flexShrink: 0,
            }}
          >
            <LocateIcon />
          </button>
        )}

        <PortHandle
          nodeId={id}
          declared={{
            tags: outTags,
            arrayed: resolvedType.arrayed,
            dimLabels: resolvedType.dimLabels,
          }}
          type="source"
          position={Position.Right}
          id="out"
          style={{
            ...DOT,
            right: -5,
            top: "50%",
            background: hasConcreteType ? tagColour : "var(--surface-2)",
          }}
          data-tags={outTags.join(",")}
          data-arrayed={resolvedType.arrayed ? "1" : "0"}
        />
      </div>
    </div>
  );
}
