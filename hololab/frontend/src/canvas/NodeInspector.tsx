import { InlineInputEditor, unconnectedInputs } from "./InlineInputEditor";
import { isConstantName } from "./constants";
import { isIfName } from "./conditional";
// Compact right-sidebar parameter editor. Changes use the existing draft autosave.

import { useId, useState, useRef, useEffect, useLayoutEffect, type ReactNode, type CSSProperties } from "react";
import { createPortal } from "react-dom";
import type { CatalogPack, GraphNode, VariableDeclarations } from "../wire";
import { MarkdownView } from "../ui/MarkdownView";
import { PackParameterField, packParameterRows, type PackParameterRow } from "./PackParameterField";
import {
  groupParameterRows,
  parameterRowError,
  parameterRowModified,
} from "./parameterGroups";
import type { ComputeNode } from "../wire";
import { ParameterPinButton } from "./ParameterPinButton";
import { parameterPinKey } from "./parameterPins";
import { parameterDifferences, parameterDifferenceText } from "./parameterDifferences";
import { NodeCommentField } from "./NodeCommentBanner";
import { certificationMessage, packCertification } from "./packCertification";

// Capture on page load, like NodeViewerFrame: workflow navigation can rewrite the URL.
const DEBUG_PARAMETERS = typeof window !== "undefined" && new URLSearchParams(window.location.search).get("debug") === "1";

export interface NodeInspectorProps {
  variables?: VariableDeclarations;
  effectiveParams?: Record<string, unknown>;
  environmentParams?: string[];
  preparationStatus?: string;
  selected: GraphNode | null;
  inputSources?: Record<string,string>;
  pack: CatalogPack | null;
  computeNodesById?: Record<string, ComputeNode>;
  onChange: (patch: Partial<GraphNode>) => void;
  onParamsChange: (patch: Record<string, unknown>) => void;
  assignment?: ReactNode;
  preview?: ReactNode;
  pinnedParams?: string[];
  onTogglePin?: (names: string[]) => void;
}

const SECTION_TITLE: CSSProperties = {
  fontSize: 10,
  fontWeight: 600,
  letterSpacing: "0.08em",
  textTransform: "uppercase",
  color: "var(--text-subtle)",
  margin: "0 0 10px",
};

const FIELD: CSSProperties = { marginBottom: 6 };

const LABEL: CSSProperties = {
  display: "flex",
  alignItems: "center",
  gap: 6,
  fontSize: "var(--fs-xs)",
  fontWeight: 400,
  color: "var(--text-muted)",
  marginBottom: 0,
};

const HINT: CSSProperties = {
  fontSize: "var(--fs-xs)",
  color: "var(--text-muted)",
  marginTop: 4,
  lineHeight: 1.4,
};

export function NodeInspector({
  variables, effectiveParams, environmentParams = [], preparationStatus,
  selected,
  inputSources,
  pack,
  computeNodesById,
  onChange,
  onParamsChange,
  assignment,
  preview,
  pinnedParams = [],
  onTogglePin,
}: NodeInspectorProps) {
  const inspectorId = useId();
  const [groupOpenOverrides, setGroupOpenOverrides] = useState<Record<string, boolean>>({});
  const scopeKey = selected && pack ? `${selected.id}:${pack.name}@${pack.version}` : "";
  const prevScopeRef = useRef(scopeKey);
  const prevErrorCountsRef = useRef<Record<string, number>>({});

  if (prevScopeRef.current !== scopeKey) {
    prevScopeRef.current = scopeKey;
    prevErrorCountsRef.current = {};
  }

  useEffect(() => {
    setGroupOpenOverrides({});
  }, [scopeKey]);

  const rows = selected && pack ? packParameterRows(pack, selected.params) : [];
  const groupedRows = selected && pack ? groupParameterRows(pack, rows) : { grouped: false, ungrouped: [], sections: [] };
  const sectionStats = selected && pack && groupedRows.grouped
    ? Object.fromEntries(
        groupedRows.sections.map((section) => {
          let errorCount = 0;
          let modifiedCount = 0;
          for (const row of section.rows) {
            if (parameterRowError(pack, selected.params, row, variables, selected.param_bindings) !== null) {
              errorCount += 1;
            }
            if (parameterRowModified(pack, selected.params, row, selected.param_bindings)) {
              modifiedCount += 1;
            }
          }
          return [section.id, { errorCount, modifiedCount }];
        }),
      )
    : {};

  useEffect(() => {
    if (!groupedRows.grouped) return;
    const prev = prevErrorCountsRef.current;
    const newlyErrored: string[] = [];
    const nextCounts: Record<string, number> = {};
    for (const section of groupedRows.sections) {
      const count = sectionStats[section.id]?.errorCount ?? 0;
      nextCounts[section.id] = count;
      if (count > 0 && count > (prev[section.id] ?? 0)) {
        newlyErrored.push(section.id);
      }
    }
    prevErrorCountsRef.current = nextCounts;
    if (newlyErrored.length > 0) {
      setGroupOpenOverrides((current) => {
        let changed = false;
        const next = { ...current };
        for (const id of newlyErrored) {
          if (next[id] !== true) {
            next[id] = true;
            changed = true;
          }
        }
        return changed ? next : current;
      });
    }
  });

  if (!selected || !pack) {
    return (
      <div
        className="hl-inspector-empty"
        style={{
          padding: "18px 20px",
          color: "var(--text-muted)",
          fontSize: "var(--fs-sm)",
          height: "100%",
          display: "flex",
          alignItems: "flex-start",
        }}
      >
        <span style={{ maxWidth: 420, lineHeight: 1.5 }}>
          Select a node on the canvas to edit its params and compute-node assignment.
        </span>
      </div>
    );
  }

  const differences = preparationStatus ? [] : parameterDifferences(pack, selected.params, effectiveParams, environmentParams, {}, selected.param_bindings);
  const differenceText = differences.map(parameterDifferenceText).join("；");
  const assignedNodeId = selected.assigned_node_id;
  // Package runtime is declared in the manifest. Prefer the selected node's
  // catalog copy during rolling upgrades, since it is the copy that supplies
  // the environment evidence below.
  const runtime = (assignedNodeId ? pack.node_environments?.[assignedNodeId]?.runtime : undefined) ?? pack.runtime;
  const envPrefix = assignedNodeId ? pack.environment_by_node?.[assignedNodeId]?.prefix : undefined;
  const environment = runtime?.mode === "host"
    ? { label: "本体环境", title: "使用节点本体 Python，不使用 conda 环境" }
    : runtime?.env
      ? {
          label: runtime.env,
          title: envPrefix
            ? `实际 conda 环境：${envPrefix}`
            : "实际 conda 环境路径暂不可用",
        }
      : { label: "未声明环境", title: "包未声明 runtime.env" };

  const certification = packCertification(pack);
  const pin = (names: string[]) => onTogglePin ? <ParameterPinButton names={names}
    algorithmKey={parameterPinKey(pack)} pinned={pinnedParams} onToggle={onTogglePin} /> : null;

  const isSectionOpen = (sectionId: string, defaultCollapsed: boolean) => {
    if (Object.prototype.hasOwnProperty.call(groupOpenOverrides, sectionId)) {
      return groupOpenOverrides[sectionId];
    }
    const errors = sectionStats[sectionId]?.errorCount ?? 0;
    return !defaultCollapsed || errors > 0;
  };

  const toggleSection = (sectionId: string, defaultCollapsed: boolean) => {
    const currentlyOpen = isSectionOpen(sectionId, defaultCollapsed);
    setGroupOpenOverrides((current) => ({ ...current, [sectionId]: !currentlyOpen }));
  };

  const allSectionsOpen = groupedRows.sections.length > 0
    && groupedRows.sections.every((section) => isSectionOpen(section.id, section.collapsed));

  const setAllSectionsOpen = (open: boolean) => {
    setGroupOpenOverrides(
      Object.fromEntries(groupedRows.sections.map((section) => [section.id, open])),
    );
  };

  const renderParameterRow = ({ name, spec, names, label, type }: PackParameterRow) => (
    <div key={name} className={`hl-inspector-field${onTogglePin ? " hl-inspector-field--pinnable" : ""}`} style={FIELD}>
      <ParameterLabel name={label} type={type} optional={spec.optional} />
      <PackParameterField key={`${selected.id}:${name}:${selected.assigned_node_id}`}
        pack={pack} params={selected.params} name={name} names={names}
        nodeId={selected.assigned_node_id ?? null}
        initialDirectory={computeNodesById?.[selected.assigned_node_id ?? ""]?.workspace_root ?? "/"}
        variables={variables} binding={selected.param_bindings?.[name]}
        effectiveValue={preparationStatus ? undefined : effectiveParams?.[name]}
        onBindingChange={variable => {
          const bindings = { ...selected.param_bindings };
          if (variable === null) delete bindings[name]; else bindings[name] = variable;
          onChange({ param_bindings: bindings });
        }}
        onChange={onParamsChange} />
      {pin(names)}
      {spec.description && <ParameterHelp key={`${selected.id}:${name}`} name={names.length > 1 ? names.join(" / ") : name}>{spec.description}</ParameterHelp>}
    </div>
  );


  return (
    <div
      className="hl-node-inspector"
      style={{
        padding: "14px",
        height: "auto",
        fontSize: "var(--fs-sm)",
        color: "var(--text-body)",
        display: "flex",
        flexDirection: "column",
        boxSizing: "border-box",
        overflow: "visible",
        minHeight: "100%",
      }}
    >
      <section className="hl-inspector-summary" aria-label="Node overview">
        <div
          className="hl-inspector-heading"
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            marginBottom: 12,
            gap: 12,
          }}
        >
          <div style={{ minWidth: 0, display: "flex", alignItems: "baseline", gap: 8 }}>
            <div
              style={{
                fontSize: "var(--fs-lg)",
                fontWeight: 600,
                lineHeight: 1.2,
                color: "var(--text)",
                letterSpacing: "-0.005em",
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
              }}
            >
              {pack.name}
            </div>
            {certification && (
              <span
                data-hl-certified=""
                role="img"
                title={certificationMessage(certification)}
                aria-label={certificationMessage(certification)}
                style={{ color: "var(--status-success)", display: "inline-flex", flex: "0 0 auto", alignSelf: "center" }}
              >
                <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.25" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                  <path d="M8 1.5 13 3.25v3.8c0 3.15-1.98 5.9-5 7.28-3.02-1.38-5-4.13-5-7.28v-3.8L8 1.5Z" />
                  <path d="m5.35 7.85 1.7 1.55 3.6-4.15" />
                </svg>
              </span>
            )}
            <div
              style={{
                fontFamily: "var(--font-mono)",
                fontSize: "var(--fs-xs)",
                color: "var(--text-muted)",
              }}
            >
              v{pack.version}{pack.version.endsWith("+") && <span aria-label="Development version"> · dev</span>}
            </div>
          </div>
          <PackDescription key={`${selected.id}:${pack.name}:${pack.version}`} pack={pack} />
        </div>

      </section>
      <NodeCommentField
        value={selected.comment ?? ""}
        onChange={(comment) => onChange({ comment })}
      />
      {isIfName(pack.name) && selected.conditional && (
        <section className="hl-inspector-execution" aria-label="IF routing" data-hl-inspector-if-routing="">
          <h3 style={SECTION_TITLE}>Routing</h3>
          <div style={{ fontSize: "var(--fs-xs)", color: "var(--text-muted)", lineHeight: 1.5 }}>
            {selected.conditional.status === "error" ? (
              <div role="alert" style={{ color: "var(--status-failed)" }}>
                条件错误：{selected.conditional.error || "条件表达式无效"}
              </div>
            ) : selected.conditional.status === "pending" ? (
              <div>
                当前 Case 选路：<strong>待刷新</strong>
                <span>（点击节点标题栏 ↻ 刷新选择，或直接执行下游/整图时自动按需解析）</span>
              </div>
            ) : (
              <div>
                当前 Case 选路：<strong>{selected.conditional.selected_port ?? "待刷新"}</strong>
                {selected.conditional.resolved_source && (
                  <span> · 来源 <code>{selected.conditional.resolved_source.node_id.slice(0, 8)}.{selected.conditional.resolved_source.port}</code></span>
                )}
              </div>
            )}
            {selected.conditional.referenced_variables.length > 0 && (
              <div style={{ fontFamily: "var(--font-mono)", marginTop: 4 }}>
                {selected.conditional.referenced_variables
                  .map(v => `${v}=${JSON.stringify(selected.conditional!.referenced_values[v])}`)
                  .join(" · ")}
              </div>
            )}
          </div>
        </section>
      )}
      {!isConstantName(pack.name) && !isIfName(pack.name) && assignment && <section className="hl-inspector-execution" aria-label="Run on">
        <h3 style={SECTION_TITLE}>Run on</h3>
        {assignment}
        <div className="hl-inspector-environment" data-tooltip={environment.title} data-tooltip-delay="150" data-tooltip-placement="below" data-tooltip-align="left" tabIndex={0}>
          环境：{environment.label}
        </div>
      </section>}
      {unconnectedInputs(pack, inputSources).length > 0 && <section className="hl-inspector-inputs hl-inspector-parameters" aria-label="Input values">
        <h3 style={{ ...SECTION_TITLE, marginTop: 18 }}>Input values</h3>
        <InlineInputEditor node={selected} pack={pack} sources={inputSources} onChange={port_values=>onChange({port_values})} />
      </section>}
      <div className="hl-inspector-parameters" role="region" aria-label="Parameters">
        <div className="hl-inspector-parameters-header" style={{ marginTop: 18 }}>
          <h3 style={{ ...SECTION_TITLE, margin: 0 }}>Parameters</h3>
          {groupedRows.grouped && groupedRows.sections.length >= 2 && (
            <button
              type="button"
              className="hl-param-groups-toggle-all"
              onClick={() => setAllSectionsOpen(!allSectionsOpen)}
            >
              {allSectionsOpen ? "全部折叠" : "全部展开"}
            </button>
          )}
        </div>
        {differenceText && <div role="status" className="hl-parameter-difference" title={differenceText}
          style={{ fontSize: "var(--fs-xs)", color: "var(--text-muted)", marginBottom: 8,
            whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>{differenceText}</div>}
        {DEBUG_PARAMETERS && <details style={{ fontSize: "var(--fs-xs)", color: "var(--text-muted)", marginBottom: 8 }}>
          <summary>将实际使用的参数</summary>
          {preparationStatus ? <p role="status">{preparationStatus}</p> : <pre style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{JSON.stringify(effectiveParams ?? {}, null, 2)}</pre>}
          {environmentParams.length > 0 && <p>环境相关、尚未变量化：{environmentParams.join(", ")}</p>}
        </details>}
        {pack.arrayable && (
          <>
            <h3 style={{ ...SECTION_TITLE, marginTop: 18 }}>Fan-out</h3>
            <div className="hl-inspector-field" style={FIELD}>
              <label className="hl-inspector-toggle-label">
                <span>并行处理数组输入 <span className="hl-parameter-type">bool</span></span>
                <input
                  type="checkbox"
                  data-hl-arrayed-toggle=""
                  checked={Boolean(selected.arrayed_toggle)}
                  onChange={(e) => onChange({ arrayed_toggle: e.target.checked })}
                  style={{ marginTop: 2 }}
                />
              </label>
                  <ParameterHelp name="Fan-out">
                    勾选后此节点的输入/输出端口变为 <code>arrayed&lt;T&gt;</code>；
                    运行时框架对每个数组元素起一个 sub-job，
                    产物聚合在 <code>{"{parent}/{port}/{element_id}/"}</code>。
                  </ParameterHelp>
            </div>
            {selected.arrayed_toggle ? (
              <div className="hl-inspector-field hl-inspector-field--nested" style={FIELD}>
                <div style={LABEL}>
                  <span>并行执行数</span><span className="hl-parameter-type">int</span>
                </div>
                <input
                  type="number"
                  min={1}
                  max={8}
                  step={1}
                  data-hl-parallelism=""
                  value={Math.max(1, Math.min(8, Number(selected.parallelism ?? 1)))}
                  onChange={(e) => {
                    const raw = Number(e.target.value);
                    const clamped = Number.isFinite(raw)
                      ? Math.max(1, Math.min(8, Math.round(raw)))
                      : 1;
                    onChange({ parallelism: clamped });
                  }}
                  style={{
                    width: "100%",
                    fontFamily: "var(--font-mono)",
                    fontVariantNumeric: "tabular-nums",
                    textAlign: "left",
                  }}
                />
                <ParameterHelp name="parallelism">
                  同时派发的 shard 上限（1–8，默认 1 = 串行）。
                  实际并发 = min(本值, 节点守护进程 <code>max_concurrent_jobs</code>)。
                  改动会 Fork 新的快照。
                </ParameterHelp>
              </div>
            ) : null}
          </>
        )}

        {Object.keys(pack.params).length === 0 ? (
          <div style={{ ...HINT, color: "var(--text-subtle)" }}>
            This pack takes no parameters.
          </div>
        ) : !groupedRows.grouped ? (
          rows.map(renderParameterRow)
        ) : (
          <div className="hl-param-groups">
            {groupedRows.ungrouped.length > 0 && (
              <div className="hl-param-group-ungrouped">
                {groupedRows.ungrouped.map(renderParameterRow)}
              </div>
            )}
            {groupedRows.sections.map((section) => {
              const open = isSectionOpen(section.id, section.collapsed);
              const stats = sectionStats[section.id] ?? { errorCount: 0, modifiedCount: 0 };
              const bodyId = `${inspectorId}-group-${section.id}`;
              return (
                <section
                  key={section.id}
                  className="hl-param-group"
                  data-hl-param-group={section.id}
                  data-open={open ? "true" : "false"}
                  data-has-error={stats.errorCount > 0 ? "true" : undefined}
                  aria-label={section.title}
                >
                  <button
                    type="button"
                    className="hl-param-group-toggle"
                    aria-expanded={open}
                    aria-controls={bodyId}
                    onClick={() => toggleSection(section.id, section.collapsed)}
                    title={section.description ?? undefined}
                  >
                    <span className="hl-param-group-chevron" aria-hidden="true">
                      <svg width="10" height="10" viewBox="0 0 12 12" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round">
                        <path d="M4.25 2.5 7.75 6l-3.5 3.5" />
                      </svg>
                    </span>
                    <span className="hl-param-group-title">{section.title}</span>
                    <span className="hl-param-group-meta">
                      {stats.errorCount > 0 && (
                        <span
                          className="hl-param-group-badge hl-param-group-badge--error"
                          role="status"
                          aria-label={`${stats.errorCount} 个参数错误`}
                        >
                          {stats.errorCount} 错
                        </span>
                      )}
                      {stats.modifiedCount > 0 && (
                        <span
                          className="hl-param-group-badge hl-param-group-badge--modified"
                          aria-label={`${stats.modifiedCount} 个已修改或已绑定参数`}
                        >
                          {stats.modifiedCount} 已改
                        </span>
                      )}
                      <span className="hl-param-group-count" aria-label={`共 ${section.rows.length} 项`}>
                        {section.rows.length}
                      </span>
                    </span>
                  </button>
                  <div id={bodyId} className="hl-param-group-body" hidden={!open}>
                    {section.description && (
                      <p className="hl-param-group-description">{section.description}</p>
                    )}
                    {section.rows.map(renderParameterRow)}
                  </div>
                </section>
              );
            })}
          </div>
        )}
      </div>
      {preview}
    </div>
  );
}

function ParameterLabel({ name, type, optional }: { name: string; type: string; optional?: boolean }) {
  const fullName = `${name}${optional ? " · optional" : ""}`;
  return <div style={LABEL}>
    <code data-tooltip={fullName} data-tooltip-when-truncated="true" data-tooltip-delay="150" data-tooltip-align="left">{name}</code>
    <span className="hl-parameter-type" data-tooltip={type} data-tooltip-when-truncated="true" data-tooltip-delay="150">{type}</span>
  </div>;
}

function ParameterHelp({ name, children }: { name: string; children: ReactNode }) {
  const id = useId();
  const anchor = useRef<HTMLButtonElement>(null);
  const card = useRef<HTMLDivElement>(null);
  const timer = useRef<ReturnType<typeof setTimeout>>();
  const [open, setOpen] = useState(false);
  const [arrowSide, setArrowSide] = useState<"left" | "right">("left");
  const [position, setPosition] = useState<CSSProperties>({ visibility: "hidden" });
  const cancelTimer = () => clearTimeout(timer.current);
  const close = () => { cancelTimer(); setOpen(false); };

  useEffect(() => () => clearTimeout(timer.current), []);
  useLayoutEffect(() => {
    if (!open || !anchor.current || !card.current) return;
    const place = () => {
      if (!anchor.current || !card.current) return;
      const row = anchor.current.closest(".hl-inspector-field")!.getBoundingClientRect();
      const visibleArea = anchor.current.closest(".hl-sidebar-content, .hl-mobile-inspector")!.getBoundingClientRect();
      if (!row.width || row.bottom < Math.max(0, visibleArea.top) || row.top > Math.min(window.innerHeight, visibleArea.bottom)) {
        setOpen(false);
        return;
      }
      const panel = anchor.current.closest(".hl-node-inspector")!.getBoundingClientRect();
      const bubble = card.current.getBoundingClientRect();
      const edge = 8;
      const viewportWidth = document.documentElement.clientWidth;
      const viewportHeight = window.innerHeight;
      let left = panel.left - bubble.width - edge;
      let top = row.top;
      let side: "left" | "right" = "left";
      if (left < edge) {
        left = panel.right + edge;
        side = "right";
        if (left + bubble.width > viewportWidth - edge) {
          left = Math.max(edge, Math.min(row.left, viewportWidth - bubble.width - edge));
          top = row.bottom + edge;
          side = "left";
        }
      }
      top = Math.max(edge, Math.min(top, viewportHeight - bubble.height - edge));
      const trigger = anchor.current.getBoundingClientRect();
      const arrowY = Math.max(8, Math.min(trigger.top + trigger.height / 2 - top - 1, bubble.height - 10));
      setArrowSide(side === "left" ? "right" : "left");
      setPosition({ left, top, visibility: "visible", "--parameter-arrow-y": `${arrowY}px` } as CSSProperties);
    };
    place();
    const dismiss = () => { clearTimeout(timer.current); setOpen(false); };
    const onKey = (event: KeyboardEvent) => { if (event.key === "Escape") dismiss(); };
    window.addEventListener("keydown", onKey);
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    };
  }, [open, name, children]);

  return <>
    <button ref={anchor} type="button" className="hl-parameter-help"
      aria-label={`Help for ${name}`} aria-describedby={open ? id : undefined}
      onPointerEnter={() => { cancelTimer(); timer.current = setTimeout(() => setOpen(true), 150); }}
      onPointerLeave={close}
      onFocus={() => { cancelTimer(); setOpen(true); }} onBlur={close}
    >?</button>
    {open && createPortal(<div ref={card} id={id} role="tooltip"
      className="hl-parameter-tooltip" data-arrow-side={arrowSide} style={position}>
      <span className="hl-parameter-tooltip-arrow" aria-hidden="true" />
      <ParameterHelpContent name={name}>{children}</ParameterHelpContent>
    </div>, document.body)}
  </>;
}

export function ParameterHelpContent({ name, children }: { name: string; children: ReactNode }) {
  return <div className="hl-parameter-tooltip-content">
    <div className="hl-parameter-tooltip-name"><code>{name}</code></div>
    <div className="hl-parameter-tooltip-description">{children}</div>
  </div>;
}

function PackDescription({ pack }: { pack: CatalogPack }) {
  const [expanded, setExpanded] = useState(false);
  const docsId = useId();
  const hasDocs = !!pack.docs?.trim();

  return <>
    {(pack.description?.trim() || hasDocs) && (
      <p className="hl-inspector-description">
        {pack.description}
        {hasDocs && <>{pack.description?.trim() ? " " : null}<button
          type="button"
          className="hl-inspector-docs-toggle"
          aria-expanded={expanded}
          aria-controls={docsId}
          onClick={() => setExpanded(value => !value)}
        >{expanded ? "Show Less" : "Read More"}</button></>}
      </p>
    )}
    {hasDocs && <div id={docsId} className="hl-inspector-docs" hidden={!expanded}
      role="region" aria-label="Pack documentation" tabIndex={0}>
      <MarkdownView source={pack.docs!} />
    </div>}
  </>;
}
