import type { CatalogPack, GraphNode } from "../wire";

export const IF_NODE_NAME = "@builtin/if";
export const IF_DISPLAY_NAME = "if";

export function isIfName(name?: string | null): boolean {
  return name === IF_NODE_NAME;
}

export function isIfGraphNode(node: Pick<GraphNode, "kind" | "operation" | "algorithm_name">): boolean {
  return (node.kind === "intrinsic" && node.operation === "if") || node.algorithm_name === IF_NODE_NAME;
}

export function isIfNodeData(data?: { pack?: { name?: string | null }; kind?: string; operation?: string } | null): boolean {
  if (!data) return false;
  return isIfName(data.pack?.name) || (data.kind === "intrinsic" && data.operation === "if");
}

export function ifFields(name: string) {
  return isIfName(name) ? { kind: "intrinsic" as const, operation: "if" as const } : {};
}

export function ifPresentation(): CatalogPack {
  return {
    name: IF_NODE_NAME,
    version: "1",
    manifest_hash: "if-v1",
    node_ids: [],
    category: ["system"],
    description: "按当前 Case 工作流变量评估 Python 条件，从 True/False 两路输入中择一透传原产物。",
    docs: "调度前在 Gateway 使用安全白名单 AST 对条件求值（严格 bool、支持短路）。未选中的独占分支不执行、不阻塞也不使下游陈旧；共享依赖仍保留。",
    source_entry: null,
    inputs: {
      true: {
        tags: ["any"],
        storage: "dir",
        description: "条件为 True 时透传的输入",
        required: false,
      },
      false: {
        tags: ["any"],
        storage: "dir",
        description: "条件为 False 时透传的输入",
        required: false,
      },
    },
    outputs: {
      out: {
        tags: ["any"],
        storage: "dir",
        description: "选中分支的原产物透传输出",
        preview: null,
      },
    },
    params: {
      condition: {
        type: "code",
        default: "",
        pinned: true,
        description: "按当前 Case 工作流变量 ID 求值的 Python 布尔条件（如 load_known_cams == True）",
        optional: false,
      },
    },
  };
}
