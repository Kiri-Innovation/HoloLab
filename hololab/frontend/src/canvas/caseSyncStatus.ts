export type CaseAttemptStatusLike = {
  state: string;
  mode?: string;
  target_node_id?: string | null;
  provenance: "executed" | "inherited" | "mixed" | null;
  inherited_nodes: number;
  executed_nodes: number;
};

export const CASE_ATTEMPT_STATE_LABELS: Record<string, string> = {
  queued: "排队",
  running: "运行中",
  recovering: "恢复中",
  pending: "待运行",
  done: "完成",
  failed: "失败",
  cancelled: "已取消",
  interrupted: "已中断",
};

/**
 * True when an attempt is an auto-created shared-canvas sync Run that carries
 * forward unaffected upstream jobs without forging downstream execution.
 */
export function isPendingSyncAttempt(
  attempt: Pick<CaseAttemptStatusLike, "state" | "mode"> | undefined,
): boolean {
  if (!attempt) return false;
  return attempt.mode === "sync" || attempt.state === "pending";
}

export function formatCaseAttemptLabel(
  attempt: CaseAttemptStatusLike,
  stateLabels: Record<string, string> = CASE_ATTEMPT_STATE_LABELS,
): string {
  if (isPendingSyncAttempt(attempt)) {
    return attempt.inherited_nodes > 0
      ? `待运行 · 已继承上游 (${attempt.inherited_nodes})`
      : "待运行";
  }
  const rawState = stateLabels[attempt.state] ?? attempt.state;
  const state = attempt.target_node_id
    ? `单节点${rawState} · ${attempt.target_node_id}`
    : rawState;
  if (attempt.provenance === "inherited") {
    return `${state} · 整格继承 (${attempt.inherited_nodes})`;
  }
  if (attempt.provenance === "mixed") {
    const label = attempt.state === "done" ? "部分继承" : "已继承";
    return `${state} · ${label} (${attempt.inherited_nodes}) · 执行 (${attempt.executed_nodes})`;
  }
  return attempt.provenance === "executed" ? `${state} · 执行记录` : state;
}
