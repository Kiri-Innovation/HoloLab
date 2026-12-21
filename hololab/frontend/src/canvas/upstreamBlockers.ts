import type { Edge, Node } from "@xyflow/react";
import type { ConditionalRouting, SnapshotJob } from "../wire";
import type { AlgorithmNodeData, NodeRuntime } from "./AlgorithmNode";
import { isIfNodeData } from "./conditional";
import { isConstantName } from "./constants";
import { isPortalInNodeData, isPortalNodeData, isPortalOutNodeData, portalSourceIdFromParams } from "./portals";

export type EffectiveEdgeResolution =
  | {
      status: "resolved";
      nodeId: string;
      port: string;
      viaIf: { ifNodeId: string; selectedPort: "true" | "false" } | null;
    }
  | { status: "pending" }
  | { status: "error"; reason: string }
  | { status: "missing_wire"; reason: string };

type GraphNodeLike = Pick<Node<any>, "id" | "type" | "data">;
type GraphEdgeLike = Pick<Edge<any>, "id" | "source" | "sourceHandle" | "target" | "targetHandle">;

function isConstantNode(node: GraphNodeLike | undefined): boolean {
  const name = (node?.data as AlgorithmNodeData | undefined)?.pack?.name ?? "";
  return isConstantName(name);
}

/**
 * Walk backwards from ``(source, sourceHandle)`` through any built-in IF nodes
 * to find the real selected upstream producer node and port.
 *
 * Uses live graph edges along the IF node's evaluated ``selected_port`` and
 * falls back to backend ``resolved_source`` when needed. Cycle-guarded.
 */
export function resolveEffectiveEdgeSource({
  source,
  sourceHandle,
  nodeById,
  edges,
  routing,
}: {
  source: string;
  sourceHandle: string;
  nodeById: ReadonlyMap<string, GraphNodeLike>;
  edges: readonly GraphEdgeLike[];
  routing: ConditionalRouting | null | undefined;
}): EffectiveEdgeResolution {
  let curId = source;
  let curPort = sourceHandle;
  let viaIf: { ifNodeId: string; selectedPort: "true" | "false" } | null = null;
  const visited = new Set<string>();

  while (true) {
    if (visited.has(curId)) {
      return { status: "error", reason: "IF 节点连线存在循环依赖，无法确定有效上游。" };
    }
    visited.add(curId);

    const curNode = nodeById.get(curId);
    if (!curNode) {
      return { status: "resolved", nodeId: curId, port: curPort, viaIf };
    }
    const curData = curNode.data as AlgorithmNodeData | undefined;
    if (isPortalOutNodeData(curData)) {
      const pid = portalSourceIdFromParams(curData?.params);
      if (!pid) {
        return {
          status: "missing_wire",
          reason: `传送门出口 ${curId} 尚未选择入口节点；请先选择入口后再运行。`,
        };
      }
      const pinNode = nodeById.get(pid);
      if (!pinNode || !isPortalInNodeData(pinNode.data as AlgorithmNodeData | undefined)) {
        return {
          status: "error",
          reason: `传送门出口 ${curId} 引用的入口节点 ${pid} 不存在。`,
        };
      }
      curId = pid;
      curPort = "in";
      continue;
    }
    if (isPortalInNodeData(curData)) {
      const inEdge = edges.find((e) => e.target === curId && (e.targetHandle ?? "") === "in");
      if (!inEdge) {
        return {
          status: "missing_wire",
          reason: `传送门入口 ${curId} 未连接上游输出；请先连接上游后再运行。`,
        };
      }
      curId = inEdge.source;
      curPort = inEdge.sourceHandle ?? "";
      continue;
    }
    if (!isIfNodeData(curData)) {
      return { status: "resolved", nodeId: curId, port: curPort, viaIf };
    }

    const decision =
      routing?.decisions[curId] ??
      (curNode.data as AlgorithmNodeData | undefined)?.conditionalDecision ??
      null;
    if (!decision) {
      return { status: "pending" };
    }
    if (decision.status === "error") {
      return {
        status: "error",
        reason: `IF 节点条件错误：${decision.error || "条件表达式无效"}`,
      };
    }

    const selectedPort = decision.selected_port;
    if (selectedPort !== "true" && selectedPort !== "false") {
      return { status: "pending" };
    }

    viaIf = { ifNodeId: curId, selectedPort };
    const selectedEdge = edges.find(
      (e) => e.target === curId && (e.targetHandle ?? "") === selectedPort,
    );
    if (selectedEdge) {
      curId = selectedEdge.source;
      curPort = selectedEdge.sourceHandle ?? "";
      continue;
    }

    if (decision.resolved_source) {
      return {
        status: "resolved",
        nodeId: decision.resolved_source.node_id,
        port: decision.resolved_source.port,
        viaIf,
      };
    }

    const branchLabel = selectedPort === "true" ? "True" : "False";
    return {
      status: "missing_wire",
      reason: `IF 节点选中分支 ${branchLabel} 未连接输入；请连接该分支后再运行。`,
    };
  }
}

function formatUpstreamLabel(
  nodeId: string,
  nodeById: ReadonlyMap<string, GraphNodeLike>,
  packDisplayName?: (name: string) => string,
): string {
  const packName = (nodeById.get(nodeId)?.data as AlgorithmNodeData | undefined)?.pack?.name;
  if (!packName) return nodeId;
  const shortName = packDisplayName ? packDisplayName(packName) : packName;
  const shortId = nodeId.length > 10 ? nodeId.slice(0, 8) : nodeId;
  return `${shortName} (${shortId})`;
}

/**
 * Compute per-node client-side upstream prerequisite blockers.
 *
 * Rules for built-in IF nodes:
 * - IF itself never runs a standalone job and never receives an upstream blocker.
 * - Inactive edges and inactive branch targets are ignored completely: an
 *   unselected branch that never ran, failed, is stale, or lacks a pack never
 *   blocks IF or any downstream consumer.
 * - Active edges leaving an IF node resolve through ``selected_port`` /
 *   ``resolved_source`` to the real upstream producer, and any missing-result
 *   message names that concrete upstream node.
 */
export function computeUpstreamBlockers({
  nodes,
  edges,
  runtimeByGraphNode,
  canvasJobs,
  routing,
  packDisplayName,
}: {
  nodes: readonly GraphNodeLike[];
  edges: readonly GraphEdgeLike[];
  runtimeByGraphNode: Readonly<Record<string, NodeRuntime | undefined>>;
  canvasJobs: readonly SnapshotJob[];
  routing: ConditionalRouting | null | undefined;
  packDisplayName?: (name: string) => string;
}): Record<string, string> {
  const blockers: Record<string, string> = {};
  const nodeById = new Map(nodes.map((node) => [node.id, node]));
  const jobById = new Map(canvasJobs.map((job) => [job.job_id, job]));

  for (const edge of edges) {
    if (blockers[edge.target]) continue;

    const targetNode = nodeById.get(edge.target);
    if (!targetNode || targetNode.type !== "algorithm") continue;
    if (isIfNodeData(targetNode.data as AlgorithmNodeData | undefined)) continue;
    if (isPortalNodeData(targetNode.data as AlgorithmNodeData | undefined)) continue;
    if (isConstantNode(targetNode)) continue;

    const resolved = resolveEffectiveEdgeSource({
      source: edge.source,
      sourceHandle: edge.sourceHandle ?? "",
      nodeById,
      edges,
      routing,
    });
    if (resolved.status === "pending") continue;
    if (resolved.status === "error" || resolved.status === "missing_wire") {
      blockers[edge.target] = resolved.reason;
      continue;
    }

    const sourceNode = nodeById.get(resolved.nodeId);
    if (!sourceNode || sourceNode.type !== "algorithm") continue;
    if (
      isConstantNode(sourceNode) ||
      isIfNodeData(sourceNode.data as AlgorithmNodeData | undefined) ||
      isPortalNodeData(sourceNode.data as AlgorithmNodeData | undefined)
    ) {
      continue;
    }

    const viaNote = resolved.viaIf
      ? `（经 IF 选中 ${resolved.viaIf.selectedPort === "true" ? "True" : "False"} 分支）`
      : "";
    const srcLabel = formatUpstreamLabel(resolved.nodeId, nodeById, packDisplayName);
    const upstream = runtimeByGraphNode[resolved.nodeId];
    if (!upstream) {
      blockers[edge.target] = `上游节点 ${srcLabel} 尚未运行${viaNote}；请先运行上游。`;
      continue;
    }
    if (["pending", "assigned", "running"].includes(upstream.state)) {
      const progress = upstream.progress?.total
        ? `（${upstream.progress.current}/${upstream.progress.total} 分片已完成）`
        : "";
      blockers[edge.target] = `上游节点 ${srcLabel} 正在运行${progress}${viaNote}；请等待完成后重试。`;
      continue;
    }
    if (upstream.state !== "done") {
      blockers[edge.target] = `上游节点 ${srcLabel} 上次运行未成功${viaNote}；请重新运行上游。`;
      continue;
    }
    const sourceJob = upstream.job_id ? jobById.get(upstream.job_id) : undefined;
    if (sourceJob?.output_handles && resolved.port && !sourceJob.output_handles[resolved.port]) {
      blockers[edge.target] = `上游节点 ${srcLabel} 未生成端口 ${resolved.port} 的产物${viaNote}；请重新运行上游。`;
    }
  }

  return blockers;
}
