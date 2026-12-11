import { useState, type ReactNode } from "react";
import { useDockPreference } from "./useDockPreference";

const tabs = [
  { id: "pulse", label: "Compute Nodes · Pulse" },
  { id: "jobs", label: "Jobs" },
] as const;

export function BottomDock({ nodes, jobs }: { nodes: ReactNode; jobs: ReactNode }) {
  const [tab, setTab] = useState<"pulse" | "jobs">("pulse");
  const [layout, setLayout] = useDockPreference("hl-layout-bottom-mode", ["tabs", "split"] as const, "tabs");
  const split = layout === "split";
  const renderTab = ({id, label}: typeof tabs[number]) => <button type="button"
    role="tab" id={`hl-bottom-tab-${id}`} aria-controls={`hl-bottom-panel-${id}`}
    aria-selected={split || tab === id} tabIndex={split || tab === id ? 0 : -1}
    onClick={() => { if (!split) setTab(id); }}>{label}</button>;

  return <section className="hl-compute-dock" aria-label="Bottom dock" data-layout={layout} style={{ gridArea: "bottom" }}>
    <div className="hl-bottom-dock-header">
      <div className="hl-dock-tabs hl-bottom-tabs" role="tablist"
        aria-label={split ? "Compute Nodes pane" : "Bottom dock"}
        onKeyDown={event => {
          if (split || !["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
          event.preventDefault();
          const next = event.key === "Home" ? "pulse" : event.key === "End" ? "jobs"
            : tab === "pulse" ? "jobs" : "pulse";
          setTab(next);
          document.getElementById(`hl-bottom-tab-${next}`)?.focus();
        }}>
        {renderTab(tabs[0])}
        {!split && renderTab(tabs[1])}
      </div>
      <div className="hl-bottom-jobs-header">
        {split && <div className="hl-dock-tabs hl-bottom-tabs" role="tablist" aria-label="Jobs pane">
          {renderTab(tabs[1])}
        </div>}
        <button type="button" className="hl-icon-button hl-button--ghost hl-bottom-layout-toggle"
          aria-label="并排显示 Jobs 和 Compute Nodes" aria-pressed={split}
          title={split ? "切换为标签布局" : "并排显示 Jobs 和 Compute Nodes"}
          onClick={() => setLayout(split ? "tabs" : "split")}>
          <svg aria-hidden="true" width="15" height="15" viewBox="0 0 16 16" fill="none"
            stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" strokeLinejoin="round">
            <rect x="2" y="2.5" width="12" height="11" rx="1.5" />
            {split ? <path d="M2 6h12M7 2.5V6" /> : <path d="M8 2.5v11" />}
          </svg>
        </button>
      </div>
    </div>
    <div className="hl-bottom-dock-panels">
      {tabs.map(({id}) => <div key={id} className="hl-dock-panel" role={split ? "region" : "tabpanel"}
        id={`hl-bottom-panel-${id}`} aria-labelledby={`hl-bottom-tab-${id}`} hidden={!split && tab !== id}>
        {id === "pulse" ? nodes : jobs}
      </div>)}
    </div>
  </section>;
}
