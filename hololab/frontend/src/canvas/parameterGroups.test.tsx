import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { CatalogPack, GraphNode } from "../wire";
import { NodeInspector } from "./NodeInspector";
import { packParameterRows } from "./PackParameterField";
import {
  groupParameterRows,
  parameterRowError,
  parameterRowModified,
} from "./parameterGroups";
import { replaceAlgorithm } from "./algorithmReplacement";
import { effectiveParameterPins } from "./parameterPins";

const groupedPack = {
  name: "community/grouped-demo",
  version: "0.1.0",
  description: "Grouped demo pack.",
  inputs: {},
  outputs: { out: { tags: ["colmap4d"], storage: "dir", description: null, preview: null } },
  param_groups: [
    { id: "core", title: "核心参数", description: "高频分辨率与采样", collapsed: false },
    { id: "solver", title: "求解器高级项", description: "仅排障或精细调参时展开", collapsed: true },
    { id: "empty_section", title: "空章节", collapsed: false },
  ],
  params: {
    unassigned_flag: {
      type: "bool",
      default: false,
      description: "未分组顶置开关",
      optional: false,
      pinned: true,
    },
    max_size: {
      type: "int",
      default: 512,
      min: 16,
      max: 2048,
      description: "长边尺寸",
      optional: false,
      group: "core",
      pinned: true,
    },
    mode: {
      type: "enum",
      values: ["fast", "quality"],
      default: "fast",
      description: "模式选择",
      optional: false,
      group: "core",
    },
    iters: {
      type: "int",
      default: 60,
      min: 1,
      description: "迭代次数",
      optional: false,
      group: "solver",
    },
    sigma: {
      type: "float",
      default: 0.05,
      min: 0.001,
      max: 1.0,
      description: "鲁棒核尺度",
      optional: false,
      group: "solver",
    },
  },
} as unknown as CatalogPack;

const legacyPack = {
  name: "community/legacy-flat",
  version: "0.1.0",
  description: "Flat legacy pack.",
  inputs: {},
  outputs: { out: { tags: ["colmap4d"], storage: "dir", description: null, preview: null } },
  params: {
    alpha: { type: "float", default: 1.0, description: "Alpha", optional: false },
    beta: { type: "int", default: 2, description: "Beta", optional: false },
  },
} as unknown as CatalogPack;

const baseNode = (pack: CatalogPack, patch: Partial<GraphNode> = {}): GraphNode => ({
  id: "node-1",
  algorithm_name: pack.name,
  algorithm_version: pack.version,
  position: { x: 0, y: 0 },
  params: {},
  assigned_node_id: null,
  ...patch,
});

describe("parameter grouping model", () => {
  it("keeps legacy packs without param_groups completely flat", () => {
    const rows = packParameterRows(legacyPack, {});
    const grouped = groupParameterRows(legacyPack, rows);
    expect(grouped.grouped).toBe(false);
    expect(grouped.sections).toEqual([]);
    expect(grouped.ungrouped.map((r) => r.name)).toEqual(["alpha", "beta"]);
  });

  it("orders declared sections, preserves ungrouped rows, and skips empty sections", () => {
    const rows = packParameterRows(groupedPack, {});
    const grouped = groupParameterRows(groupedPack, rows);
    expect(grouped.grouped).toBe(true);
    expect(grouped.ungrouped.map((r) => r.name)).toEqual(["unassigned_flag"]);
    expect(grouped.sections.map((s) => ({
      id: s.id,
      title: s.title,
      collapsed: s.collapsed,
      names: s.rows.map((r) => r.name),
    }))).toEqual([
      { id: "core", title: "核心参数", collapsed: false, names: ["max_size", "mode"] },
      { id: "solver", title: "求解器高级项", collapsed: true, names: ["iters", "sigma"] },
    ]);
  });

  it("never drops parameters with unknown group ids in mixed-version payloads", () => {
    const mixedPack = {
      ...groupedPack,
      params: {
        ...groupedPack.params,
        future_knob: {
          type: "string",
          default: "x",
          description: null,
          optional: false,
          group: "future_group",
        },
      },
    } as unknown as CatalogPack;
    const grouped = groupParameterRows(mixedPack, packParameterRows(mixedPack, {}));
    const fallback = grouped.sections.find((s) => s.id === "future_group");
    expect(fallback).toBeDefined();
    expect(fallback?.collapsed).toBe(false);
    expect(fallback?.unknown).toBe(true);
    expect(fallback?.rows.map((r) => r.name)).toEqual(["future_knob"]);
  });

  it("detects scalar validation errors, enum mismatches, broken variable bindings, and modifications", () => {
    const rows = packParameterRows(groupedPack, {});
    const byName = Object.fromEntries(rows.map((r) => [r.name, r]));

    expect(parameterRowError(groupedPack, {}, byName.iters, {})).toBeNull();
    expect(parameterRowError(groupedPack, { iters: "not-an-int" }, byName.iters, {})).not.toBeNull();
    expect(parameterRowError(groupedPack, { iters: 0 }, byName.iters, {})).toContain("最小值");
    expect(parameterRowError(groupedPack, { sigma: 2.5 }, byName.sigma, {})).toContain("最大值");
    expect(parameterRowError(groupedPack, { mode: "invalid" }, byName.mode, {})).toContain("可选范围");
    expect(
      parameterRowError(
        groupedPack,
        {},
        byName.iters,
        { wrong_type: { type: "string", default: "a" } },
        { iters: "wrong_type" },
      ),
    ).toContain("绑定变量");
    expect(
      parameterRowError(
        groupedPack,
        {},
        byName.iters,
        { good_int: { type: "int", default: 10 } },
        { iters: "good_int" },
      ),
    ).toBeNull();

    expect(parameterRowModified(groupedPack, {}, byName.iters)).toBe(false);
    expect(parameterRowModified(groupedPack, { iters: 60 }, byName.iters)).toBe(false);
    expect(parameterRowModified(groupedPack, { iters: 90 }, byName.iters)).toBe(true);
    expect(parameterRowModified(groupedPack, {}, byName.iters, { iters: "good_int" })).toBe(true);
  });
});

describe("NodeInspector grouped rendering", () => {
  it("renders legacy packs flat without group wrappers", () => {
    const html = renderToStaticMarkup(
      <NodeInspector
        selected={baseNode(legacyPack)}
        pack={legacyPack}
        inputSources={{}}
        onChange={() => {}}
        onParamsChange={() => {}}
        assignment={<span>Kiri4090</span>}
      />,
    );
    expect(html).not.toContain("hl-param-groups");
    expect(html).not.toContain("data-hl-param-group=");
    expect(html).toContain(">alpha</code>");
    expect(html).toContain(">beta</code>");
  });

  it("renders ordered flat collapsible headers without numeric counts, preserves pins and variable binding controls", () => {
    const html = renderToStaticMarkup(
      <NodeInspector
        selected={baseNode(groupedPack, { params: { max_size: 768 }, param_bindings: { iters: "v_iters" } })}
        pack={groupedPack}
        variables={{ v_iters: { type: "int", default: 40 } }}
        inputSources={{}}
        pinnedParams={effectiveParameterPins({}, groupedPack)}
        onTogglePin={() => {}}
        onChange={() => {}}
        onParamsChange={() => {}}
        assignment={<span>Kiri4090</span>}
      />,
    );
    expect(html).toContain("hl-param-groups");
    expect(html).toContain('data-hl-param-group="core" data-open="true"');
    expect(html).toContain('data-hl-param-group="solver" data-open="false"');
    expect(html).toContain("核心参数");
    expect(html).toContain("求解器高级项");
    expect(html).not.toContain("空章节");
    // Toggle-all control shown when >= 2 sections exist
    expect(html).toContain("全部展开");
    // No numeric counts (param counts, modified counts, or numeric error badges) on headers
    expect(html).not.toContain("hl-param-group-count");
    expect(html).not.toContain("hl-param-group-badge");
    expect(html).not.toContain("已改");
    // Variable binding select preserved inside collapsed section DOM
    expect(html).toContain('aria-label="iters 绑定变量"');
    // Pin buttons preserved for grouped and ungrouped fields
    expect(html).toContain('aria-label="Unpin max_size on all community/grouped-demo@0.1.0 nodes in this workflow"');
    expect(html).toContain('aria-label="Unpin unassigned_flag on all community/grouped-demo@0.1.0 nodes in this workflow"');
  });

  it("auto-expands a default-collapsed section and shows a non-numeric error indicator when a contained parameter is invalid", () => {
    const html = renderToStaticMarkup(
      <NodeInspector
        selected={baseNode(groupedPack, {
          params: { sigma: 99 },
          param_bindings: { iters: "missing_var" },
        })}
        pack={groupedPack}
        variables={{}}
        inputSources={{}}
        onChange={() => {}}
        onParamsChange={() => {}}
        assignment={<span>Kiri4090</span>}
      />,
    );
    expect(html).toContain('data-hl-param-group="solver" data-open="true" data-has-error="true"');
    expect(html).toContain('class="hl-param-group-error"');
    expect(html).toContain('aria-label="此分组包含参数错误"');
    expect(html).not.toContain("2 错");
    expect(html).not.toContain("hl-param-group-count");
  });

  it("preserves workflow variable bindings during algorithm replacement when only group metadata changes", () => {
    const oldPack = {
      ...legacyPack,
      params: {
        iters: { type: "int", default: 60, description: "old", optional: false, pinned: false },
      },
    } as unknown as CatalogPack;
    const newPack = {
      ...oldPack,
      version: "0.2.0",
      param_groups: [{ id: "solver", title: "Solver", collapsed: true }],
      params: {
        iters: { type: "int", default: 60, description: "new", optional: false, pinned: false, group: "solver" },
      },
    } as unknown as CatalogPack;
    const node = {
      id: "n1",
      position: { x: 0, y: 0 },
      data: {
        pack: oldPack,
        params: {},
        param_bindings: { iters: "v_iters" },
        assigned_node_id: null,
      },
    };
    const replaced = replaceAlgorithm(node, newPack);
    expect(replaced.data.param_bindings).toEqual({ iters: "v_iters" });
  });
});
