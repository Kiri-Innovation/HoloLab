import { Modal } from "../ui/Modal";
import "./workflowToolbar.css";
import { RecipeFileActions } from "./RecipeFileActions";
// Top bar: workflow name + autosave status pill + Run button.
//
// Edits stream immediately over WS; the gateway debounces disk writes
// for 800 ms (see ``useWorkflowFile``). ``saveStatus`` +
// ``onSaveRetry`` drive the pill that replaces it: quiescent when
// nothing's changed, ``Saving…`` mid-request, ``Save failed · Retry``
// on network error (click to reattempt), etc.

import { useState } from "react";
import type { RunSummary } from "./RecentJobsPanel";
import { STATE_COLOURS } from "./AlgorithmNode";
import { CopyRefButton } from "./CopyRefButton";
import { SaveStatusPill } from "./SaveStatusPill";
import { ThemeToggle } from "../theme/ThemeToggle";
import { CHIP_STYLE, CONTROL_STYLE, PRIMARY_CONTROL_STYLE } from "../ui/controlStyles";
import type { SaveStatus } from "./useDraftAutosave";

export interface WorkflowToolbarProps {
  onOpenPacks?: () => void;
  onRecipeOpen?: (id: string) => void;
  onRecipeReload?: () => Promise<void>;
  workflowId: string | null;
  name: string;
  nodeCount: number;
  connected: boolean;
  httpDegraded?: boolean;
  running: boolean;
  summary: RunSummary | null;
  onNameChange: (name: string) => void;
  onRun: () => Promise<void>;
  // Navigate back to the Gallery landing. Replaces the old "new" and
  // "load" buttons — creating and switching between workflows is now
  // driven from the Gallery cards, not the canvas toolbar.
  onExitToGallery: () => void;
  // Autosave status + retry hook (see ``useDraftAutosave``).
  saveStatus: SaveStatus;
  onSaveRetry: () => Promise<void>;
  // Count of draft nodes whose results are stale vs the latest
  // snapshot — self_dirty + upstream_dirty combined. Zero when no
  // workflow is open or when viewing a historical snapshot. Drives
  // the "陈旧: N" chip; click pans to the earliest one. Same source
  // of truth as the per-node amber badge (canvas/staleness.ts).
  staleCount?: number;
  onLocateEarliestStale?: () => void;
}

export function WorkflowToolbar({
  workflowId, onRecipeOpen, onRecipeReload, onOpenPacks,
  name,
  nodeCount,
  connected,
  httpDegraded = false,
  running,
  summary,
  onNameChange,
  onRun,
  onExitToGallery,
  saveStatus,
  onSaveRetry,
  staleCount = 0,
  onLocateEarliestStale,
}: WorkflowToolbarProps) {
  const [runError, setRunError] = useState("");
  const [message, setMessage] = useState<string>("");
  const [messageColour, setMessageColour] = useState<string>("var(--text-muted)");

  const flash = (m: string, colour = "var(--text-muted)") => {
    setMessage(m);
    setMessageColour(colour);
    window.setTimeout(() => setMessage(""), 4000);
  };

  const doRun = async () => {
    try {
      await onRun();
      flash("run started", "var(--success)");
    } catch (e) {
      setRunError((e as Error).message);
    }
  };

  return (
    <div className="hl-workflow-toolbar"
      style={{
        display: "flex",
        alignItems: "center",
        gap: 10,
        height: 44,
        padding: "0 12px",
        borderBottom: "1px solid var(--border)",
        background: "var(--bg)",
        fontSize: "var(--fs-sm)",
      }}
    >
      <button
        type="button"
        onClick={onExitToGallery}
        data-tooltip="返回流程列表" aria-label="返回流程列表" aria-description="back to workflows"
        style={{
          ...CONTROL_STYLE,
          fontWeight: 600,
          color: "var(--text)",
          gap: 6,
          letterSpacing: "-0.01em",
        }}
      >
        <span aria-hidden="true" style={{ color: "var(--text-subtle)", fontSize: "var(--fs-md)" }}>←</span>
        HoloLab
      </button>
      <div
        style={{
          width: 1,
          height: "var(--control-h-sm)",
          background: "var(--border)",
          margin: "0 4px",
        }}
      />
      <input
        value={name}
        onChange={(e) => onNameChange(e.target.value)}
        placeholder="workflow name"
        className="wf-name-input"
        style={{
          ...CONTROL_STYLE,
          flex: "0 1 240px",
          padding: "0 8px",
          color: "var(--text)",
          fontWeight: 600,
        }}
      />
      {onOpenPacks && <button type="button" onClick={onOpenPacks} style={CONTROL_STYLE}>Pack Manager</button>}
      {onRecipeOpen && <RecipeFileActions compact workflowId={workflowId} beforeExport={onSaveRetry} onOpen={onRecipeOpen} onReload={onRecipeReload} onSave={onSaveRetry} />}
      {workflowId && (
        <span
          style={{
            ...CHIP_STYLE,
            fontFamily: "var(--font-mono)",
            letterSpacing: "0.02em",
          }}
        >
          {workflowId.slice(0, 8)}
        </span>
      )}
      <span
        data-connection-state={!connected ? "connecting" : httpDegraded ? "degraded" : "connected"}
        title={
          !connected
            ? "正在重新连接网关实时通道"
            : httpDegraded
              ? "实时通道已连接，但 HTTP 接口请求失败，部分数据可能未同步"
              : "已连接到网关"
        }
        style={{
          display: "inline-flex",
          alignItems: "center",
          gap: 5,
          height: "var(--control-h-sm)",
          fontSize: "var(--fs-xs)",
          color: !connected ? "var(--error)" : httpDegraded ? "var(--warning)" : "var(--success)",
        }}
      >
        <span
          style={{
            width: 6,
            height: 6,
            borderRadius: "var(--radius-pill)",
            background: !connected ? "var(--error)" : httpDegraded ? "var(--warning)" : "var(--success)",
          }}
        />
        {!connected ? "connecting…" : httpDegraded ? "HTTP 异常" : "connected"}
      </span>
      {summary && summary.total > 0 && (
        <span
          style={{
            ...CHIP_STYLE,
            gap: 8,
          }}
          title="jobs in the current workflow: done / running / failed / pending"
        >
          <SummaryPip label={summary.done} colour={STATE_COLOURS.done} />
          <SummaryPip label={summary.running} colour={STATE_COLOURS.running} />
          <SummaryPip label={summary.failed} colour={STATE_COLOURS.failed} />
          <SummaryPip label={summary.pending} colour={STATE_COLOURS.pending} />
          <span style={{ color: "var(--text-subtle)" }}>of {summary.total}</span>
        </span>
      )}
      {staleCount > 0 && onLocateEarliestStale && (
        <button
          type="button"
          onClick={onLocateEarliestStale}
          data-tooltip="定位陈旧节点" aria-label="定位陈旧节点" aria-description={`${staleCount} 个节点结果陈旧 · 点击定位到最早需重跑的节点`}
          style={{
            ...CHIP_STYLE,
            gap: 6,
            cursor: "pointer",
            borderColor: "var(--warning)",
            background: "var(--warning-soft)",
            color: "var(--warning)",
            fontWeight: "var(--fw-semibold)",
          }}
        >
          <span
            aria-hidden
            style={{
              width: 7,
              height: 7,
              borderRadius: "var(--radius-pill)",
              background: "var(--warning)",
            }}
          />
          陈旧 {staleCount} · 定位
        </button>
      )}
      <div style={{ flex: 1 }} />
      <span
        style={{
          color: messageColour,
          fontSize: "var(--fs-xs)",
          minWidth: 100,
          textAlign: "right",
          height: "var(--control-h-sm)",
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "flex-end",
          transition: "opacity var(--dur-fast) var(--ease)",
        }}
      >
        {message}
      </span>
      <Modal open={!!runError} onClose={() => setRunError("")} title="无法运行工作流">
        <div role="alert" style={{whiteSpace: "pre-wrap", overflowWrap: "anywhere"}}>{runError}</div>
      </Modal>
      {workflowId && (
        <CopyRefButton
          kind="workflow"
          id={workflowId}
          label="引用整张流程"
          comment={`${name} · ${nodeCount} 个节点`}
          referenceDisplay={{ title: name, subtitle: `${nodeCount} 个节点 · 当前已保存流程` }}
        />
      )}
      <ThemeToggle />
      <SaveStatusPill
        status={saveStatus}
        onRetry={() => {
          void onSaveRetry().catch(e => flash(String(e), "var(--error)"));
        }}
      />
      <button data-tooltip={running ? "正在运行" : "运行流程"} aria-label={running ? "正在运行" : "运行流程"}
        style={{ ...PRIMARY_CONTROL_STYLE, opacity: running ? 0.7 : 1 }}
        onClick={doRun}
        disabled={running}
      >
        {running ? "Running…" : "Run"}
      </button>
    </div>
  );
}

function SummaryPip({ label, colour }: { label: number; colour: string }) {
  return (
    <span
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: 4,
        color: label > 0 ? "var(--text)" : "var(--text-subtle)",
        fontVariantNumeric: "tabular-nums",
      }}
    >
      <span
        style={{
          width: 7,
          height: 7,
          borderRadius: "var(--radius-pill)",
          background: colour,
          opacity: label > 0 ? 1 : 0.35,
        }}
      />
      {label}
    </span>
  );
}
