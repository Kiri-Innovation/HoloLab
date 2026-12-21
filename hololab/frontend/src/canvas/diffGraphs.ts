import { samePackage } from "../packageIdentity";
import { inlineIdentity } from "./inlineValues";
// Structural diff between two WorkflowGraph objects.
//
// Only structural fields are compared; cosmetic fields (position, preview_open)
// are intentionally excluded. Matching the "structural vs cosmetic" table in
// docs/workflow-schema.md.

import type { WorkflowGraph, GraphNode, GraphEdge } from "../wire";
import type { PackDefaults } from "./staleness";
import { graphNodeLabel, isAlgorithmGraphNode } from "./nodeMeta";
import { isPortalGraphNode, resolveThroughPortals } from "./portals";

export interface DiffItem {
  description: string;
}

// Stable structural fingerprint of one edge — used for set membership.
function edgeKey(e: GraphEdge): string {
  return `${e.source}\0${e.sourceHandle}\0${e.target}\0${e.targetHandle}`;
}

// Display name for a graph node: use algorithm_name as the human label.
function nodeName(n: GraphNode): string {
  return graphNodeLabel(n);
}

export function diffGraphs(
  draft: WorkflowGraph,
  snap: WorkflowGraph,
  // Manifest defaults lookup — same normalisation staleness.ts applies
  // for the badge (see the block comment there). Passing this keeps
  // the "结构改动" sentinel row and the per-node amber badge in
  // lockstep: neither fires on a pure default-fill difference. Default
  // returns ``{}`` so legacy callers reproduce the pre-normalisation
  // compare exactly.
  _packDefaults: PackDefaults = () => ({}),
  portDefaults: PackDefaults = () => ({}),
): DiffItem[] {
  const items: DiffItem[] = [];

  // Views and portals are excluded from compared executable nodes; edges are
  // normalized through portals so equivalent direct/portal rewiring and portal
  // ID renames produce no spurious structural diff.
  const allSnapAlgo = snap.nodes.filter(isAlgorithmGraphNode);
  const allDraftAlgo = draft.nodes.filter(isAlgorithmGraphNode);
  const snapNodes = allSnapAlgo.filter((n) => !isPortalGraphNode(n));
  const draftNodes = allDraftAlgo.filter((n) => !isPortalGraphNode(n));
  const snapIds = new Set(snapNodes.map((n) => n.id));
  const draftIds = new Set(draftNodes.map((n) => n.id));
  const normalizeEdges = (allNodes: GraphNode[], validIds: Set<string>, rawEdges: GraphEdge[]) => {
    const out: GraphEdge[] = [];
    for (const e of rawEdges) {
      if (!validIds.has(e.target)) continue;
      const srcNode = allNodes.find((n) => n.id === e.source);
      if (srcNode && isPortalGraphNode(srcNode)) {
        const resolved = resolveThroughPortals(allNodes, rawEdges, e.source, e.sourceHandle);
        if (resolved && validIds.has(resolved.nodeId)) {
          out.push({ ...e, source: resolved.nodeId, sourceHandle: resolved.port });
        } else {
          out.push({ ...e, source: `__unresolved_portal__:${e.source}` });
        }
      } else if (validIds.has(e.source)) {
        out.push(e);
      }
    }
    return out;
  };
  const snapEdges = normalizeEdges(allSnapAlgo, snapIds, snap.edges);
  const draftEdges = normalizeEdges(allDraftAlgo, draftIds, draft.edges);
  const snapById = new Map<string, GraphNode>(snapNodes.map((n) => [n.id, n]));
  const draftById = new Map<string, GraphNode>(draftNodes.map((n) => [n.id, n]));

  // Combined name lookup for edge descriptions (draft wins for added nodes).
  const nameById = new Map<string, string>();
  for (const n of snapNodes) nameById.set(n.id, nodeName(n));
  for (const n of draftNodes) nameById.set(n.id, nodeName(n));

  // --- nodes added ---
  for (const n of draftNodes) {
    if (!snapById.has(n.id)) {
      items.push({ description: `新增节点 ${nodeName(n)}` });
    }
  }

  // --- nodes removed ---
  for (const n of snapNodes) {
    if (!draftById.has(n.id)) {
      items.push({ description: `删除节点 ${nodeName(n)}` });
    }
  }

  // --- changed nodes (present in both) ---
  for (const dn of draftNodes) {
    const sn = snapById.get(dn.id);
    if (!sn) continue;
    const label = nodeName(dn);
    if (inlineIdentity(dn, draftEdges, portDefaults(dn.algorithm_name, dn.algorithm_version)) !== inlineIdentity(sn, snapEdges)) items.push({description: `节点 ${label} 端口内联值已改`});

    if (
      !samePackage(dn.algorithm_name, dn.algorithm_version, sn.algorithm_name, sn.algorithm_version)
    ) {
      items.push({
        description: `节点 ${label} 算法: ${sn.algorithm_name}@${sn.algorithm_version} → ${dn.algorithm_name}@${dn.algorithm_version}`,
      });
    }

    if (dn.assigned_node_id !== sn.assigned_node_id) {
      items.push({
        description: `节点 ${label} 执行节点: ${sn.assigned_node_id ?? "未指定"} → ${dn.assigned_node_id ?? "未指定"}`,
      });
    }

    // arrayed_toggle — structural (fans out at dispatch). Old snapshots
    // predate this field; treat missing as false so a diff surfaces only
    // when the draft actually turns it on.
    const dArr = Boolean(dn.arrayed_toggle);
    const sArr = Boolean(sn.arrayed_toggle);
    if (dArr !== sArr) {
      items.push({
        description: `节点 ${label} arrayed 并行: ${sArr ? "开" : "关"} → ${dArr ? "开" : "关"}`,
      });
    }

    // parallelism — structural (bounds fan-out shard concurrency). Old
    // snapshots predate this field; treat missing as 1 so the diff only
    // fires when the draft moves off the default.
    const dPar = Math.max(1, Number(dn.parallelism ?? 1));
    const sPar = Math.max(1, Number(sn.parallelism ?? 1));
    if (dPar !== sPar) {
      items.push({
        description: `节点 ${label} 并行执行数: ${sPar} → ${dPar}`,
      });
    }

    if (JSON.stringify(dn.assembly ?? null) !== JSON.stringify(sn.assembly ?? null)) items.push({description: `节点 ${label} 组装槽位、顺序或轴名已改`});
    // Compare supplied effective values; missing historical fields stay missing.
    const dp = dn.params ?? {};
    const sp = sn.params ?? {};
    const keys = new Set([...Object.keys(dp), ...Object.keys(sp)]);
    for (const key of [...keys].sort()) {
      const dv = dp[key];
      const sv = sp[key];
      if (JSON.stringify(dv) !== JSON.stringify(sv)) {
        const from = key in sp ? JSON.stringify(sv) : "(未设置)";
        const to = key in dp ? JSON.stringify(dv) : "(未设置)";
        items.push({ description: `节点 ${label} 参数 ${key}: ${from} → ${to}` });
      }
    }
  }

  // --- edges added / removed ---
  const snapEdgeKeys = new Map<string, GraphEdge>(snapEdges.map((e) => [edgeKey(e), e]));
  const draftEdgeKeys = new Map<string, GraphEdge>(draftEdges.map((e) => [edgeKey(e), e]));

  const edgeDesc = (e: GraphEdge): string => {
    const src = nameById.get(e.source) ?? e.source;
    const tgt = nameById.get(e.target) ?? e.target;
    return `${src}.${e.sourceHandle} → ${tgt}.${e.targetHandle}`;
  };

  for (const [k, e] of draftEdgeKeys) {
    if (!snapEdgeKeys.has(k)) {
      items.push({ description: `新增连线: ${edgeDesc(e)}` });
    }
  }
  for (const [k, e] of snapEdgeKeys) {
    if (!draftEdgeKeys.has(k)) {
      items.push({ description: `断开连线: ${edgeDesc(e)}` });
    }
  }

  return items;
}
