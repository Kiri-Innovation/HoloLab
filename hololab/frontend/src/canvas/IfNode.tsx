import { useMemo } from "react";
import { Position, useEdges, useNodes, type NodeProps } from "@xyflow/react";
import type { AlgorithmNodeData } from "./AlgorithmNode";
import { useCanvasContext } from "./CanvasContext";
import { NodeCardHeader } from "./NodeCardHeader";
import { NodeCommentBanner } from "./NodeCommentBanner";
import { PinnedParameters } from "./PinnedParameters";
import { PortHandle } from "./PortHandle";
import { effectiveOutputType } from "./edgeLabels";
import { assemblyFields } from "./assembly";
import { constantFields } from "./constants";
import { IF_DISPLAY_NAME, ifFields } from "./conditional";
import { packCertification } from "./packCertification";
import { NODE_CARD_BORDER } from "./previewDimensions";
import { firstTagColour } from "../tags";
import type { GraphNode } from "../wire";

const NODE_WIDTH = 220;

const DOT: React.CSSProperties = {
  borderRadius: "var(--radius-pill)",
};

const PORT_ROW: React.CSSProperties = {
  display: "flex",
  alignItems: "center",
  gap: 8,
  fontSize: "var(--fs-xs)",
  padding: "var(--space-1) 0",
  minHeight: 20,
  color: "var(--text-body)",
  lineHeight: "var(--lh-ui)",
};

function formatReferencedValue(value: unknown): string {
  if (value === true) return "True";
  if (value === false) return "False";
  if (value === null || value === undefined) return "None";
  return JSON.stringify(value);
}

export function IfNode({ id, data, selected }: NodeProps) {
  const d = data as AlgorithmNodeData;
  const { onRefreshIfSelection, ifRefreshingByNode } = useCanvasContext();
  const nodes = useNodes();
  const edges = useEdges();

  const decision = d.conditionalDecision ?? null;
  const inactive = Boolean(d.branchInactive);
  const refreshing = Boolean(ifRefreshingByNode?.[id]);
  const rawCondition = typeof d.params?.condition === "string" ? d.params.condition : "";

  const selectedPort = decision?.status === "resolved" ? decision.selected_port : null;
  const isStale = decision?.status === "pending" && decision.cache_state === "stale";
  const isPending = !decision || decision.status === "pending";
  const wiredInputs = useMemo(
    () => edges.filter((e) => e.target === id).map((e) => e.targetHandle ?? ""),
    [edges, id],
  );
  const hasTrueWire = wiredInputs.includes("true");
  const hasFalseWire = wiredInputs.includes("false");
  const missingSelectedWire =
    selectedPort !== null &&
    ((selectedPort === "true" && !hasTrueWire) || (selectedPort === "false" && !hasFalseWire));

  const errorText =
    decision?.status === "error"
      ? decision.error || "条件表达式无效"
      : missingSelectedWire
        ? `选中分支 '${selectedPort}' 未连接输入`
        : d.staleness?.kind === "invalid_params" || d.staleness?.kind === "invalid_edge"
          ? d.staleness.title
          : null;

  const resolvedOutput = useMemo(() => {
    const graphNodes: GraphNode[] = nodes.flatMap((n) => {
      const nd = n.data as AlgorithmNodeData;
      if (!nd?.pack) return [];
      return [
        {
          id: n.id,
          ...assemblyFields(nd.assembly),
          ...constantFields(nd.pack.name),
          ...ifFields(nd.pack.name),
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
    const catalogByKey = new Map(
      nodes.flatMap((n) => {
        const nd = n.data as AlgorithmNodeData;
        return nd?.pack ? [[`${nd.pack.name}@${nd.pack.version}`, nd.pack] as const] : [];
      }),
    );
    return effectiveOutputType(id, "out", {
      nodes: graphNodes,
      edges: edges.map((e) => ({
        ...e,
        sourceHandle: e.sourceHandle ?? "",
        targetHandle: e.targetHandle ?? "",
      })),
      catalogByKey,
    });
  }, [id, nodes, edges, selectedPort]);

  const statusTone = errorText
    ? "error"
    : selectedPort
      ? "success"
      : isStale
        ? "warning"
        : "neutral";
  const statusConclusion = errorText
    ? "条件/连线异常"
    : selectedPort === "true"
      ? "选路: True"
      : selectedPort === "false"
        ? "选路: False"
        : "待刷新";

  const referencedEntries = decision
    ? decision.referenced_variables.map((v) => `${v}=${formatReferencedValue(decision.referenced_values[v])}`)
    : [];
  const detailParts: string[] = [];
  if (rawCondition) detailParts.push(`条件：${rawCondition}`);
  if (referencedEntries.length > 0) detailParts.push(referencedEntries.join(" · "));
  if (errorText) {
    detailParts.push(errorText);
  } else if (selectedPort) {
    detailParts.push(`当前 Case 选中 ${selectedPort} 分支并透传原产物。`);
  } else if (isStale) {
    detailParts.push("条件或引用变量已变化，缓存已失效；点击 ↻ 刷新选择，或直接执行下游/整图按需解析。");
  } else {
    detailParts.push("当前 Case 尚未缓存选择；点击 ↻ 刷新选择，或直接执行下游/整图按需解析。");
  }

  const inputEntries = Object.entries(d.pack.inputs);
  const outTags = resolvedOutput.tags.length ? resolvedOutput.tags : (d.pack.outputs.out?.tags ?? ["any"]);
  const outDeclared = {
    tags: outTags,
    arrayed: resolvedOutput.arrayed,
    dimLabels: resolvedOutput.dimLabels,
  };
  const certification = packCertification(d.pack);

  return (
    <div
      className="hololab-node"
      data-hololab-node="algorithm"
      data-graph-node-id={id}
      data-hl-intrinsic="if"
      data-hl-if-status={errorText ? "error" : selectedPort ?? (isStale ? "stale" : "pending")}
      data-hl-if-cache-state={decision?.cache_state ?? (isPending ? "uncached" : "fresh")}
      data-hl-branch-inactive={inactive ? "true" : undefined}
      style={{
        width: NODE_WIDTH,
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
      <NodeCardHeader
        id={id}
        name={d.pack.name}
        displayName={IF_DISPLAY_NAME}
        version={d.pack?.version ?? "1"}
        subtitle={`v${d.pack?.version ?? "1"}`}
        certification={certification}
        status={{
          tone: statusTone,
          conclusion: statusConclusion,
          reason: detailParts.join(" · "),
          action: d.readOnly ? "这是快照冻结的选路记录。" : "点击 ↻ 刷新选择，或选中节点在右侧检查器编辑条件。",
        }}
        actions={
          !d.readOnly && onRefreshIfSelection ? (
            <button
              type="button"
              className="hl-icon-button hl-button--ghost nodrag"
              data-hl-if-refresh=""
              aria-label="刷新选择"
              data-tooltip={refreshing ? "正在刷新选择…" : "刷新选择"}
              disabled={refreshing}
              onClick={(event) => {
                event.stopPropagation();
                onRefreshIfSelection(id);
              }}
              style={{
                width: 22,
                height: 22,
                padding: 0,
                display: "inline-grid",
                placeItems: "center",
                color: isStale ? "var(--warning, #d97706)" : "var(--text-muted)",
              }}
            >
              <svg
                width="13"
                height="13"
                viewBox="0 0 16 16"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.5"
                strokeLinecap="round"
                strokeLinejoin="round"
                aria-hidden="true"
              >
                <path d="M13.5 8a5.5 5.5 0 1 1-1.35-3.62" />
                <path d="M13.5 2.75v2.75h-2.75" />
              </svg>
            </button>
          ) : undefined
        }
      />

      {errorText && (
        <div
          role="alert"
          data-hl-if-error=""
          style={{
            color: "var(--status-failed)",
            padding: "6px 12px 0",
            fontSize: "var(--fs-xs)",
            lineHeight: 1.4,
            overflowWrap: "anywhere",
          }}
        >
          {errorText}
        </div>
      )}

      <div
        style={{
          display: "grid",
          gridTemplateColumns: "1fr 1fr",
          columnGap: "var(--space-2)",
          padding: "var(--space-2) var(--space-3)",
          minHeight: 24,
        }}
      >
        <div style={{ display: "flex", flexDirection: "column" }}>
          {inputEntries.map(([portName, spec]) => {
            const isSelected = !inactive && selectedPort === portName;
            const isUnselected = !inactive && selectedPort !== null && selectedPort !== portName;
            const branchState = inactive
              ? "skipped"
              : isSelected
                ? "selected"
                : isUnselected
                  ? "skipped"
                  : undefined;
            const isWired = wiredInputs.includes(portName);
            return (
              <div
                key={`in-${portName}`}
                data-port={portName}
                data-branch-state={branchState}
                style={{ ...PORT_ROW, position: "relative" }}
              >
                <PortHandle
                  nodeId={id}
                  declared={{ tags: spec.tags, arrayed: false, dimLabels: [] }}
                  type="target"
                  position={Position.Left}
                  id={portName}
                  style={{
                    ...DOT,
                    background: !isWired ? "var(--surface-2)" : firstTagColour(spec.tags),
                  }}
                  data-tags={spec.tags.join(",")}
                  data-required="0"
                />
                <PortHandle
                  asText
                  nodeId={id}
                  id={portName}
                  type="target"
                  position={Position.Left}
                  declared={{ tags: spec.tags, arrayed: false, dimLabels: [] }}
                  style={{
                    color: isUnselected ? "var(--text-subtle)" : "var(--text-body)",
                    opacity: isUnselected ? 0.58 : 1,
                    fontFamily: "var(--font-mono)",
                    whiteSpace: "nowrap",
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    minWidth: 0,
                  }}
                >
                  {portName}
                </PortHandle>
              </div>
            );
          })}
        </div>

        <div style={{ display: "flex", flexDirection: "column", alignItems: "flex-end" }}>
          <div
            data-port="out"
            style={{ ...PORT_ROW, position: "relative", justifyContent: "flex-end" }}
          >
            <PortHandle
              asText
              nodeId={id}
              id="out"
              type="source"
              position={Position.Right}
              declared={outDeclared}
              style={{
                color: "var(--text-body)",
                fontFamily: "var(--font-mono)",
                whiteSpace: "nowrap",
                overflow: "hidden",
                textOverflow: "ellipsis",
                minWidth: 0,
                textAlign: "right",
              }}
            >
              out
            </PortHandle>
            <PortHandle
              nodeId={id}
              declared={outDeclared}
              type="source"
              position={Position.Right}
              id="out"
              style={{
                ...DOT,
                background: firstTagColour(outTags),
              }}
              data-tags={outTags.join(",")}
            />
          </div>
        </div>
      </div>

      <PinnedParameters id={id} data={d} wheelOwner="canvas" />
    </div>
  );
}
