import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { tokenizePython } from "./pythonHighlight";
import { CodeEditor } from "./CodeEditor";
import { WorkflowVariables, WorkflowVariableFields } from "./WorkflowVariables";
import { PackParameterField, matchingVariables } from "./PackParameterField";
import { validateConnection } from "./connectionValidation";
import { effectiveOutputType } from "./edgeLabels";
import { ifFields, ifPresentation, isIfGraphNode, isIfNodeData } from "./conditional";
import { effectiveParameterPins, parameterPinKey } from "./parameterPins";
import { computeUpstreamBlockers } from "./upstreamBlockers";
import { deriveRoutingFromCache, matchesCachedIfSelection } from "./ifSelectionCache";
import { buildTree, computeMatches } from "./packTree";
import { SnapshotNodeInspector } from "./SnapshotNodeInspector";
import type { CachedIfSelection, CatalogPack, ConditionalRouting, GraphNode, SnapshotJob, VariableDeclarations } from "../wire";

describe("pythonHighlight tokenizer", () => {
  it("tokenizes Python keywords, booleans, identifiers, operators, strings, numbers, and comments", () => {
    const src = "load_known_cams == True and count >= 2 # rig mode\nlabel = 'cams'";
    const tokens = tokenizePython(src);
    expect(tokens.map((t) => t.text).join("")).toBe(src);
    expect(tokens).toContainEqual({ kind: "identifier", text: "load_known_cams" });
    expect(tokens).toContainEqual({ kind: "operator", text: "==" });
    expect(tokens).toContainEqual({ kind: "boolean", text: "True" });
    expect(tokens).toContainEqual({ kind: "keyword", text: "and" });
    expect(tokens).toContainEqual({ kind: "number", text: "2" });
    expect(tokens).toContainEqual({ kind: "comment", text: "# rig mode" });
    expect(tokens).toContainEqual({ kind: "string", text: "'cams'" });
  });

  it("handles triple-quoted and escaped strings losslessly", () => {
    const src = 's = """line1\nline2""" + "a\\"b"';
    const tokens = tokenizePython(src);
    expect(tokens.map((t) => t.text).join("")).toBe(src);
    expect(tokens.filter((t) => t.kind === "string")).toHaveLength(2);
  });
});

describe("CodeEditor", () => {
  it("renders monospace Python syntax highlighting and preserves exact raw multiline string", () => {
    const raw = "load_known_cams == True\nand not fallback # note";
    const html = renderToStaticMarkup(
      <CodeEditor name="condition" value={raw} onChange={() => {}} />,
    );
    expect(html).toContain("data-hl-code-editor");
    expect(html).toContain('aria-label="condition"');
    expect(html).toContain('<span class="hl-py-boolean">True</span>');
    expect(html).toContain('<span class="hl-py-keyword">and</span>');
    expect(html).toContain('<span class="hl-py-comment"># note</span>');
    expect(html).toContain(raw);
  });
});

describe("WorkflowVariables and PackParameterField with bool, string, and code", () => {
  it("renders bool checkbox (never select/text), string input, and CodeEditor for code variables", () => {
    const variables: VariableDeclarations = {
      load_known_cams: { type: "bool", default: false },
      cond_code: { type: "code", default: "load_known_cams == True" },
      tag_str: { type: "string", default: "rig" },
    };
    const values = { load_known_cams: true };
    const html = renderToStaticMarkup(
      <WorkflowVariables
        variables={variables}
        values={values}
        browseNodeFor={() => undefined}
        onChange={() => {}}
      />,
    );
    expect(html).toContain('aria-label="load_known_cams 当前值"');
    expect(html).toContain('type="checkbox"');
    expect(html).toContain('checked=""');
    expect(html).not.toContain("<select aria-label=\"load_known_cams 当前值\"");
    expect(html).not.toContain("本地值为空");
    expect(html).toContain('aria-label="cond_code 当前值"');
    expect(html).toContain("data-hl-code-editor");
    expect(html).toContain('<span class="hl-py-boolean">True</span>');
    expect(html).toContain('aria-label="tag_str 当前值"');

    // Inherited shared default when Case has no local override
    const inheritedHtml = renderToStaticMarkup(
      <WorkflowVariables
        variables={{ load_known_cams: { type: "bool", default: true } }}
        values={{}}
        browseNodeFor={() => undefined}
        onChange={() => {}}
      />,
    );
    expect(inheritedHtml).toContain('data-value-source="default"');
    expect(inheritedHtml).toContain('type="checkbox"');
    expect(inheritedHtml).toContain('checked=""');

    // Read-only disables bool checkbox and hides edit controls
    const readOnlyHtml = renderToStaticMarkup(
      <WorkflowVariables
        variables={{ load_known_cams: { type: "bool", default: false } }}
        values={{ load_known_cams: true }}
        browseNodeFor={() => undefined}
        onChange={() => {}}
        readOnly
      />,
    );
    expect(readOnlyHtml).toContain('disabled=""');
    expect(readOnlyHtml).not.toContain('aria-label="添加变量"');
    expect(readOnlyHtml).not.toContain('aria-label="编辑变量 load_known_cams"');

    const fieldsHtml = renderToStaticMarkup(
      <WorkflowVariableFields
        variable="load_known_cams"
        declaration={variables.load_known_cams}
        variables={variables}
        values={{ load_known_cams: "not-a-bool" }}
        onChange={() => {}}
        onFinish={() => {}}
      />,
    );
    expect(fieldsHtml).toContain('aria-label="load_known_cams 默认值"');
    expect(fieldsHtml).toContain('type="checkbox"');
    expect(fieldsHtml).toContain("请填写布尔值");
  });

  it("matches code and string variables interchangeably and renders CodeEditor for code params", () => {
    const variables: VariableDeclarations = {
      load_known_cams: { type: "bool", default: true },
      py_expr: { type: "code", default: "x == 1" },
      plain: { type: "string", default: "abc" },
      p: { type: "path", default: "/a" },
    };
    expect(matchingVariables(variables, "bool")).toEqual(["load_known_cams"]);
    expect(matchingVariables(variables, "code")).toEqual(["py_expr", "plain"]);
    expect(matchingVariables(variables, "string")).toEqual(["py_expr", "plain"]);

    const pack = {
      name: "test/code-pack",
      version: "0.1.0",
      params: {
        script: { type: "code", default: "", description: null, optional: false },
      },
      inputs: {},
      outputs: {},
    } as unknown as CatalogPack;

    const html = renderToStaticMarkup(
      <PackParameterField
        pack={pack}
        params={{ script: "flag == True" }}
        name="script"
        names={["script"]}
        nodeId={null}
        initialDirectory="/"
        variables={variables}
        onBindingChange={() => {}}
        onChange={() => {}}
      />,
    );
    expect(html).toContain("data-hl-code-editor");
    expect(html).toContain("flag == True");
    expect(html).toContain('<span class="hl-py-boolean">True</span>');
  });
});

describe("IF node type propagation and connection validation", () => {
  const rigPack = {
    name: "k4d/rig-calibration-load",
    version: "0.1.1",
    inputs: {},
    outputs: { cams: { tags: ["colmap-cams"], storage: "dir", description: null, preview: null } },
    params: {},
  } as unknown as CatalogPack;
  const imgFramePack = {
    name: "test/img-frame",
    version: "0.1.0",
    inputs: {},
    outputs: {
      out: {
        tags: ["image"],
        arrayed: true,
        dim_labels: ["frame"],
        storage: "dir",
        description: null,
        preview: null,
      },
    },
    params: {},
  } as unknown as CatalogPack;
  const undistortPack = {
    name: "community/image-undistort-colmap4d",
    version: "0.7.0",
    inputs: {
      cams: { tags: ["colmap-cams"], storage: "dir", description: null, required: true },
    },
    outputs: {
      cams: { tags: ["colmap-cams"], storage: "dir", description: null, preview: null },
    },
    params: {},
  } as unknown as CatalogPack;
  const imgCamConsumer = {
    name: "test/img-cam-consumer",
    version: "0.1.0",
    inputs: {
      frames: {
        tags: ["image"],
        arrayed: true,
        dim_labels: ["cam"],
        require_axis_label_match: true,
        storage: "dir",
        description: null,
        required: true,
      },
    },
    outputs: {},
    params: {},
  } as unknown as CatalogPack;
  const ifPack = ifPresentation();

  const catalogByKey = new Map<string, CatalogPack>([
    [`${rigPack.name}@${rigPack.version}`, rigPack],
    [`${imgFramePack.name}@${imgFramePack.version}`, imgFramePack],
    [`${undistortPack.name}@${undistortPack.version}`, undistortPack],
    [`${imgCamConsumer.name}@${imgCamConsumer.version}`, imgCamConsumer],
    [`${ifPack.name}@${ifPack.version}`, ifPack],
  ]);

  it("propagates selected branch type & axes and rejects incompatible downstream edges", () => {
    const nodes: GraphNode[] = [
      {
        id: "rig",
        kind: "algorithm",
        algorithm_name: rigPack.name,
        algorithm_version: rigPack.version,
        position: { x: 0, y: 0 },
        params: {},
        assigned_node_id: null,
      },
      {
        id: "img_f",
        kind: "algorithm",
        algorithm_name: imgFramePack.name,
        algorithm_version: imgFramePack.version,
        position: { x: 0, y: 100 },
        params: {},
        assigned_node_id: null,
      },
      {
        id: "if1",
        ...ifFields(ifPack.name),
        algorithm_name: ifPack.name,
        algorithm_version: ifPack.version,
        position: { x: 200, y: 50 },
        params: { condition: "load_known_cams == True" },
        assigned_node_id: null,
        conditional: {
          node_id: "if1",
          condition: "load_known_cams == True",
          status: "resolved",
          result: true,
          selected_port: "true",
          unselected_port: "false",
          referenced_variables: ["load_known_cams"],
          referenced_values: { load_known_cams: true },
          resolved_source: { node_id: "rig", port: "cams" },
          error: null,
        },
      },
      {
        id: "undistort",
        kind: "algorithm",
        algorithm_name: undistortPack.name,
        algorithm_version: undistortPack.version,
        position: { x: 400, y: 0 },
        params: {},
        assigned_node_id: null,
      },
      {
        id: "cam_consumer",
        kind: "algorithm",
        algorithm_name: imgCamConsumer.name,
        algorithm_version: imgCamConsumer.version,
        position: { x: 400, y: 120 },
        params: {},
        assigned_node_id: null,
      },
    ];
    const edges = [
      { id: "e1", source: "rig", sourceHandle: "cams", target: "if1", targetHandle: "true" },
      { id: "e2", source: "img_f", sourceHandle: "out", target: "if1", targetHandle: "false" },
    ];
    const ctx = { nodes, edges, catalogByKey };

    expect(effectiveOutputType("if1", "out", ctx)).toEqual({
      tags: ["colmap-cams"],
      arrayed: false,
      dimLabels: [],
    });
    expect(
      validateConnection(
        { source: "if1", sourceHandle: "out", target: "undistort", targetHandle: "cams" },
        ctx,
      ).ok,
    ).toBe(true);
    expect(
      validateConnection(
        { source: "if1", sourceHandle: "out", target: "cam_consumer", targetHandle: "frames" },
        ctx,
      ).ok,
    ).toBe(false);

    // Flip to false branch (image[frame]) -> rejected by image[cam] due to axis label mismatch!
    const nodesFalse = nodes.map((n) =>
      n.id === "if1"
        ? {
            ...n,
            conditional: {
              ...n.conditional!,
              result: false,
              selected_port: "false" as const,
              unselected_port: "true" as const,
            },
          }
        : n,
    );
    const ctxFalse = { nodes: nodesFalse, edges, catalogByKey };
    expect(effectiveOutputType("if1", "out", ctxFalse)).toEqual({
      tags: ["image"],
      arrayed: true,
      dimLabels: ["frame"],
    });
    const axisVerdict = validateConnection(
      { source: "if1", sourceHandle: "out", target: "cam_consumer", targetHandle: "frames" },
      ctxFalse,
    );
    expect(axisVerdict.ok).toBe(false);
    expect(axisVerdict.reason).toContain("轴名称不匹配");
  });
});

describe("computeUpstreamBlockers with built-in IF node", () => {
  const ifNode = {
    id: "d644ce95-324d-4d77-afca-8601a3d640cd",
    type: "algorithm",
    data: { pack: ifPresentation() },
  };
  const rigNode = {
    id: "30f8683a-e7ae-4262-85b1-821d650593a3",
    type: "algorithm",
    data: { pack: { name: "k4d/rig-calibration-load", version: "0.1.1" } },
  };
  const sfmNode = {
    id: "nmwyi8fssh",
    type: "algorithm",
    data: { pack: { name: "community/colmap-sfm", version: "0.5.2" } },
  };
  const timedNode = {
    id: "nmwyi8imgs",
    type: "algorithm",
    data: { pack: { name: "community/load-images", version: "0.1.0" } },
  };
  const undistortNode = {
    id: "nmwyi8p65j",
    type: "algorithm",
    data: { pack: { name: "community/image-undistort-colmap4d", version: "0.7.0" } },
  };
  const nodes = [ifNode, rigNode, sfmNode, timedNode, undistortNode];
  const edges = [
    { id: "e-true", source: rigNode.id, sourceHandle: "cams", target: ifNode.id, targetHandle: "true" },
    { id: "e-false", source: sfmNode.id, sourceHandle: "cams", target: ifNode.id, targetHandle: "false" },
    { id: "e-out", source: ifNode.id, sourceHandle: "out", target: undistortNode.id, targetHandle: "cams" },
    { id: "e-img", source: timedNode.id, sourceHandle: "timed_images", target: undistortNode.id, targetHandle: "timed_images" },
  ];
  const shortName = (name: string) => name.split("/").pop() ?? name;

  it("never blocks IF or downstream on unselected unrun branch (False branch selected)", () => {
    const routing: ConditionalRouting = {
      decisions: {
        [ifNode.id]: {
          node_id: ifNode.id,
          condition: "load_known_cams == True",
          status: "resolved",
          result: false,
          selected_port: "false",
          unselected_port: "true",
          error: null,
          referenced_variables: ["load_known_cams"],
          referenced_values: { load_known_cams: false },
          resolved_source: { node_id: sfmNode.id, port: "cams" },
        },
      },
      active_nodes: [ifNode.id, sfmNode.id, timedNode.id, undistortNode.id],
      inactive_nodes: [rigNode.id],
      inactive_edges: ["e-true"],
    };
    const jobs = [
      { job_id: "j-sfm", graph_node_id: sfmNode.id, state: "done", output_handles: { cams: "h-sfm" } },
      { job_id: "j-img", graph_node_id: timedNode.id, state: "done", output_handles: { timed_images: "h-img" } },
    ] as unknown as SnapshotJob[];
    const blockers = computeUpstreamBlockers({
      nodes,
      edges,
      runtimeByGraphNode: {
        [sfmNode.id]: { job_id: "j-sfm", state: "done" },
        [timedNode.id]: { job_id: "j-img", state: "done" },
        // rigNode intentionally never ran!
      },
      canvasJobs: jobs,
      routing,
      packDisplayName: shortName,
    });
    expect(blockers[ifNode.id]).toBeUndefined();
    expect(blockers[undistortNode.id]).toBeUndefined();
  });

  it("checks only the selected True branch and names the concrete upstream node when unrun", () => {
    const routing: ConditionalRouting = {
      decisions: {
        [ifNode.id]: {
          node_id: ifNode.id,
          condition: "load_known_cams == True",
          status: "resolved",
          result: true,
          selected_port: "true",
          unselected_port: "false",
          error: null,
          referenced_variables: ["load_known_cams"],
          referenced_values: { load_known_cams: true },
          resolved_source: { node_id: rigNode.id, port: "cams" },
        },
      },
      active_nodes: [ifNode.id, rigNode.id, timedNode.id, undistortNode.id],
      inactive_nodes: [sfmNode.id],
      inactive_edges: ["e-false"],
    };
    const jobs = [
      { job_id: "j-img", graph_node_id: timedNode.id, state: "done", output_handles: { timed_images: "h-img" } },
    ] as unknown as SnapshotJob[];
    // Case 1: rig-calibration-load not run yet (sfm failed) -> blocker names rig-calibration-load, NOT IF or colmap-sfm
    const unrunBlockers = computeUpstreamBlockers({
      nodes,
      edges,
      runtimeByGraphNode: {
        [sfmNode.id]: { job_id: "j-sfm-fail", state: "failed" },
        [timedNode.id]: { job_id: "j-img", state: "done" },
      },
      canvasJobs: jobs,
      routing,
      packDisplayName: shortName,
    });
    expect(unrunBlockers[ifNode.id]).toBeUndefined();
    expect(unrunBlockers[undistortNode.id]).toContain("rig-calibration-load");
    expect(unrunBlockers[undistortNode.id]).toContain("True");
    expect(unrunBlockers[undistortNode.id]).not.toContain(ifNode.id);

    // Case 2: rig-calibration-load done (sfm still failed/unrun) -> ZERO blockers
    const readyBlockers = computeUpstreamBlockers({
      nodes,
      edges,
      runtimeByGraphNode: {
        [rigNode.id]: { job_id: "j-rig", state: "done" },
        [sfmNode.id]: { job_id: "j-sfm-fail", state: "failed" },
        [timedNode.id]: { job_id: "j-img", state: "done" },
      },
      canvasJobs: [
        ...jobs,
        { job_id: "j-rig", graph_node_id: rigNode.id, state: "done", output_handles: { cams: "h-rig" } } as unknown as SnapshotJob,
      ],
      routing,
      packDisplayName: shortName,
    });
    expect(readyBlockers[ifNode.id]).toBeUndefined();
    expect(readyBlockers[undistortNode.id]).toBeUndefined();
  });

  it("never reports IF as an unrun algorithm node while routing is pending, and surfaces condition errors", () => {
    const pendingBlockers = computeUpstreamBlockers({
      nodes,
      edges,
      runtimeByGraphNode: {
        [timedNode.id]: { job_id: "j-img", state: "done" },
      },
      canvasJobs: [],
      routing: null,
      packDisplayName: shortName,
    });
    expect(pendingBlockers[ifNode.id]).toBeUndefined();
    expect(pendingBlockers[undistortNode.id]).toBeUndefined();

    const errRouting: ConditionalRouting = {
      decisions: {
        [ifNode.id]: {
          node_id: ifNode.id,
          condition: "unknown_var == True",
          status: "error",
          result: null,
          selected_port: null,
          unselected_port: null,
          error: "未知工作流变量: unknown_var",
          referenced_variables: ["unknown_var"],
          referenced_values: {},
          resolved_source: null,
        },
      },
      active_nodes: [ifNode.id, rigNode.id, sfmNode.id, timedNode.id, undistortNode.id],
      inactive_nodes: [],
      inactive_edges: [],
    };
    const errBlockers = computeUpstreamBlockers({
      nodes,
      edges,
      runtimeByGraphNode: {
        [timedNode.id]: { job_id: "j-img", state: "done" },
      },
      canvasJobs: [],
      routing: errRouting,
      packDisplayName: shortName,
    });
    expect(errBlockers[undistortNode.id]).toContain("IF 节点条件错误");
  });

  it("identifies built-in IF without interface_snapshot, matches search, and renders read-only snapshot inspector", () => {
    expect(
      isIfGraphNode({
        kind: "intrinsic",
        operation: "if",
        algorithm_name: "@builtin/if",
      }),
    ).toBe(true);
    expect(isIfNodeData({ pack: ifPresentation() })).toBe(true);
    const tree = buildTree([ifPresentation()]);
    expect(computeMatches(tree, "if").matched.size).toBe(1);
    expect(computeMatches(tree, "分支").matched.size).toBe(1);

    const snapHtml = renderToStaticMarkup(
      <SnapshotNodeInspector
        graphNodeId={ifNode.id}
        pack={ifPresentation()}
        job={null}
        frozenParams={{ condition: "load_known_cams == True" }}
        frozenConditional={{
          node_id: ifNode.id,
          condition: "load_known_cams == True",
          status: "resolved",
          result: true,
          selected_port: "true",
          unselected_port: "false",
          error: null,
          referenced_variables: ["load_known_cams"],
          referenced_values: { load_known_cams: true },
          resolved_source: { node_id: rigNode.id, port: "cams" },
        }}
      />,
    );
    expect(snapHtml).toContain("data-hl-snapshot-if");
    expect(snapHtml).toContain("load_known_cams == True");
    expect(snapHtml).not.toContain("Re-run from here");

    // Pin visibility: unspecified follows default pinned:true; explicit [] overrides to hidden!
    const ifPack = ifPresentation();
    expect(effectiveParameterPins({}, ifPack)).toEqual(["condition"]);
    expect(effectiveParameterPins({ [parameterPinKey(ifPack)]: [] }, ifPack)).toEqual([]);
    expect(effectiveParameterPins({ [parameterPinKey(ifPack)]: ["condition"] }, ifPack)).toEqual(["condition"]);
  });
});

describe("deriveRoutingFromCache & matchesCachedIfSelection", () => {
  const variables: VariableDeclarations = {
    load_known_cams: { type: "bool", default: false },
    note: { type: "string", default: "a" },
  };
  const ifPack = ifPresentation();
  const makeNodes = (condition = "load_known_cams == True") => [
    { id: "rig", type: "algorithm", data: { pack: { name: "k4d/rig", version: "0.1.0", inputs: {}, outputs: { cams: { tags: ["cam"] } }, params: {} } } },
    { id: "rig_alt", type: "algorithm", data: { pack: { name: "k4d/rig-alt", version: "0.1.0", inputs: {}, outputs: { cams: { tags: ["cam"] } }, params: {} } } },
    { id: "sfm", type: "algorithm", data: { pack: { name: "community/sfm", version: "0.1.0", inputs: {}, outputs: { cams: { tags: ["cam"] } }, params: {} } } },
    { id: "if1", type: "algorithm", data: { pack: ifPack, params: { condition }, param_bindings: {} } },
    { id: "und", type: "algorithm", data: { pack: { name: "k4d/undistort", version: "0.1.0", inputs: { cams: { tags: ["cam"] } }, outputs: {}, params: {} } } },
  ];
  const makeEdges = (trueSrc = "rig") => [
    { id: "e_t", source: trueSrc, sourceHandle: "cams", target: "if1", targetHandle: "true" },
    { id: "e_f", source: "sfm", sourceHandle: "cams", target: "if1", targetHandle: "false" },
    { id: "e_o", source: "if1", sourceHandle: "out", target: "und", targetHandle: "cams" },
  ];
  const cachedTrue: CachedIfSelection = {
    node_id: "if1",
    case_id: "case-synth",
    condition_expr: "load_known_cams == True",
    input_signature: "sig-1",
    status: "resolved",
    updated_ts: 100,
    decision: {
      node_id: "if1",
      condition: "load_known_cams == True",
      status: "resolved",
      result: true,
      selected_port: "true",
      unselected_port: "false",
      referenced_variables: ["load_known_cams"],
      referenced_values: { load_known_cams: true },
      resolved_source: null,
      error: null,
    },
  };

  it("restores matching cache synchronously, tolerates unrelated var changes, and recomputes resolved_source on live rewiring", () => {
    const nodes = makeNodes();
    const edges = makeEdges("rig");
    const routing = deriveRoutingFromCache({
      nodes,
      edges,
      variables,
      caseValues: { load_known_cams: true, note: "changed-unrelated" },
      caseCache: { if1: cachedTrue },
    });
    expect(routing?.decisions.if1.status).toBe("resolved");
    expect(routing?.decisions.if1.selected_port).toBe("true");
    expect(routing?.decisions.if1.cache_state).toBe("fresh");
    expect(routing?.decisions.if1.resolved_source).toEqual({ node_id: "rig", port: "cams" });
    expect(routing?.inactive_nodes).toContain("sfm");

    // Rewiring `true` port immediately points resolved_source to `rig_alt` without citing old `rig`
    const rewired = deriveRoutingFromCache({
      nodes,
      edges: makeEdges("rig_alt"),
      variables,
      caseValues: { load_known_cams: true },
      caseCache: { if1: cachedTrue },
    });
    expect(rewired?.decisions.if1.resolved_source).toEqual({ node_id: "rig_alt", port: "cams" });
  });

  it("marks stale when condition or referenced variable changes (including strict bool vs int) and uncached when missing", () => {
    const nodes = makeNodes();
    const edges = makeEdges();
    expect(
      matchesCachedIfSelection(cachedTrue, nodes[3].data as any, variables, { load_known_cams: 1 }),
    ).toBe(false);

    const staleVar = deriveRoutingFromCache({
      nodes,
      edges,
      variables,
      caseValues: { load_known_cams: false },
      caseCache: { if1: cachedTrue },
    });
    expect(staleVar?.decisions.if1.status).toBe("pending");
    expect(staleVar?.decisions.if1.cache_state).toBe("stale");
    expect(staleVar?.decisions.if1.selected_port).toBeNull();

    const staleCond = deriveRoutingFromCache({
      nodes: makeNodes("not load_known_cams"),
      edges,
      variables,
      caseValues: { load_known_cams: true },
      caseCache: { if1: cachedTrue },
    });
    expect(staleCond?.decisions.if1.status).toBe("pending");
    expect(staleCond?.decisions.if1.cache_state).toBe("stale");

    const uncached = deriveRoutingFromCache({
      nodes,
      edges,
      variables,
      caseValues: { load_known_cams: true },
      caseCache: {},
    });
    expect(uncached?.decisions.if1.status).toBe("pending");
    expect(uncached?.decisions.if1.cache_state).toBe("uncached");

    // Pending/stale IF must NOT block downstream Run button (auto-schedules fresh on demand)
    const blockers = computeUpstreamBlockers({
      nodes: nodes as any,
      edges: edges as any,
      runtimeByGraphNode: {},
      canvasJobs: [],
      routing: staleVar,
    });
    expect(blockers.und).toBeUndefined();
  });

  it("checks real upstream dependencies for inactive branch nodes and nested IF inside inactive branches", () => {
    const vars: VariableDeclarations = {
      outer_flag: { type: "bool", default: false },
      inner_flag: { type: "bool", default: true },
    };
    const nestedNodes = [
      { id: "prep", type: "algorithm", data: { pack: { name: "test/prep", version: "0.1.0", inputs: {}, outputs: { out: { tags: ["cam"] } }, params: {} } } },
      { id: "alt", type: "algorithm", data: { pack: { name: "test/alt", version: "0.1.0", inputs: {}, outputs: { out: { tags: ["cam"] } }, params: {} } } },
      { id: "if_inner", type: "algorithm", data: { pack: ifPack, params: { condition: "inner_flag == True" }, param_bindings: {} } },
      { id: "rig_post", type: "algorithm", data: { pack: { name: "test/rig-post", version: "0.1.0", inputs: { cams: { tags: ["cam"] } }, outputs: { cams: { tags: ["cam"] } }, params: {} } } },
      { id: "sfm", type: "algorithm", data: { pack: { name: "test/sfm", version: "0.1.0", inputs: {}, outputs: { cams: { tags: ["cam"] } }, params: {} } } },
      { id: "if_outer", type: "algorithm", data: { pack: ifPack, params: { condition: "outer_flag == True" }, param_bindings: {} } },
      { id: "und", type: "algorithm", data: { pack: { name: "test/undistort", version: "0.1.0", inputs: { cams: { tags: ["cam"] } }, outputs: {}, params: {} } } },
    ];
    const nestedEdges = [
      { id: "e1", source: "prep", sourceHandle: "out", target: "if_inner", targetHandle: "true" },
      { id: "e2", source: "alt", sourceHandle: "out", target: "if_inner", targetHandle: "false" },
      { id: "e3", source: "if_inner", sourceHandle: "out", target: "rig_post", targetHandle: "cams" },
      { id: "e4", source: "rig_post", sourceHandle: "cams", target: "if_outer", targetHandle: "true" },
      { id: "e5", source: "sfm", sourceHandle: "cams", target: "if_outer", targetHandle: "false" },
      { id: "e6", source: "if_outer", sourceHandle: "out", target: "und", targetHandle: "cams" },
    ];
    const cache: Record<string, CachedIfSelection> = {
      if_outer: {
        node_id: "if_outer", case_id: "c1", condition_expr: "outer_flag == True", input_signature: "s1", status: "resolved", updated_ts: 1,
        decision: { node_id: "if_outer", condition: "outer_flag == True", status: "resolved", result: false, selected_port: "false", unselected_port: "true", referenced_variables: ["outer_flag"], referenced_values: { outer_flag: false }, resolved_source: null, error: null },
      },
      if_inner: {
        node_id: "if_inner", case_id: "c1", condition_expr: "inner_flag == True", input_signature: "s2", status: "resolved", updated_ts: 1,
        decision: { node_id: "if_inner", condition: "inner_flag == True", status: "resolved", result: true, selected_port: "true", unselected_port: "false", referenced_variables: ["inner_flag"], referenced_values: { inner_flag: true }, resolved_source: null, error: null },
      },
    };
    const routing = deriveRoutingFromCache({
      nodes: nestedNodes,
      edges: nestedEdges,
      variables: vars,
      caseValues: { outer_flag: false, inner_flag: true },
      caseCache: cache,
    });
    expect(routing?.inactive_nodes).toEqual(expect.arrayContaining(["prep", "alt", "if_inner", "rig_post"]));
    expect(routing?.decisions.if_inner?.selected_port).toBe("true");
    expect(routing?.decisions.if_inner?.resolved_source).toEqual({ node_id: "prep", port: "out" });

    // Even though rig_post is inactive, its Run button MUST check its real selected upstream `prep` (and NOT `alt`),
    // while active `und` checks ONLY `sfm`!
    const b1 = computeUpstreamBlockers({
      nodes: nestedNodes as any,
      edges: nestedEdges as any,
      runtimeByGraphNode: { sfm: { job_id: "j-sfm", state: "done" } },
      canvasJobs: [{ job_id: "j-sfm", graph_node_id: "sfm", state: "done", output_handles: { cams: "h-sfm" } } as any],
      routing,
    });
    expect(b1.und).toBeUndefined();
    expect(b1.prep).toBeUndefined();
    expect(b1.rig_post).toContain("test/prep");
    expect(b1.rig_post).not.toContain("test/alt");

    // Once `prep` runs manually (even though `alt` never ran!), `rig_post` unlocks!
    const b2 = computeUpstreamBlockers({
      nodes: nestedNodes as any,
      edges: nestedEdges as any,
      runtimeByGraphNode: {
        sfm: { job_id: "j-sfm", state: "done" },
        prep: { job_id: "j-prep", state: "done" },
      },
      canvasJobs: [
        { job_id: "j-sfm", graph_node_id: "sfm", state: "done", output_handles: { cams: "h-sfm" } } as any,
        { job_id: "j-prep", graph_node_id: "prep", state: "done", output_handles: { out: "h-prep" } } as any,
      ],
      routing,
    });
    expect(b2.rig_post).toBeUndefined();
  });
});
