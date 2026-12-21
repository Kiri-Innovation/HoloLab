import "./scope-filter.css";

export type PanelScope = "case" | "all";

export const PANEL_SCOPE_CHOICES = ["case", "all"] as const;

export interface ScopeFilterProps {
  panel: "runs" | "jobs";
  scope: PanelScope;
  onChange: (next: PanelScope) => void;
  caseName?: string | null;
  caseAvailable: boolean;
  ariaLabel: string;
}

/** Compact segmented toggle for switching a panel between the active Case and
 *  all records in the current workflow. */
export function ScopeFilter({
  panel,
  scope,
  onChange,
  caseName,
  caseAvailable,
  ariaLabel,
}: ScopeFilterProps) {
  const caseTitle = caseAvailable
    ? `仅显示当前 Case${caseName ? `「${caseName}」` : ""}`
    : "当前工作流尚未加载 Case";
  return (
    <div
      className="hl-scope-toggle"
      role="group"
      aria-label={ariaLabel}
      data-hl-scope-toggle={panel}
      data-hl-scope={scope}
    >
      <button
        type="button"
        className="hl-scope-toggle__btn"
        aria-pressed={scope === "case"}
        data-hl-scope-option="case"
        disabled={!caseAvailable}
        title={caseTitle}
        onClick={() => onChange("case")}
      >
        当前 Case
      </button>
      <button
        type="button"
        className="hl-scope-toggle__btn"
        aria-pressed={scope === "all"}
        data-hl-scope-option="all"
        title="显示本工作流全部 Case 与无 Case 历史记录"
        onClick={() => onChange("all")}
      >
        本工作流全部
      </button>
    </div>
  );
}
