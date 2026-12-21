import { useEffect, useMemo, useState } from "react";
import type { ComputeNode } from "../wire";

export interface WorkflowArtifactRootsState {
  workflow_id: string;
  revision: number;
  roots: Record<string, string>;
}

export function useWorkflowArtifactRoots(workflowId: string | null, reconnect: number) {
  const [state, setState] = useState<WorkflowArtifactRootsState | null>(null);
  const [error, setError] = useState("");
  const [savingNode, setSavingNode] = useState<string | null>(null);

  useEffect(() => {
    setState(null);
    setError("");
    if (!workflowId) return;
    const abort = new AbortController();
    const refresh = async () => {
      try {
        const response = await fetch(
          `/api/workflows/${encodeURIComponent(workflowId)}/artifact-roots`,
          { signal: abort.signal },
        );
        if (!response.ok) throw new Error(await response.text());
        const next: WorkflowArtifactRootsState = await response.json();
        if (abort.signal.aborted) return;
        setState((previous) => {
          if (previous?.workflow_id === next.workflow_id && previous.revision > next.revision) {
            return previous;
          }
          return next;
        });
        setError("");
      } catch (reason) {
        if (!abort.signal.aborted) setError(String(reason));
      }
    };
    void refresh();
    const timer = window.setInterval(() => void refresh(), 10000);
    window.addEventListener("focus", refresh);
    return () => {
      abort.abort();
      window.clearInterval(timer);
      window.removeEventListener("focus", refresh);
    };
  }, [workflowId, reconnect]);

  const current = state?.workflow_id === workflowId ? state : null;

  const setRoot = async (nodeId: string, path: string | null): Promise<boolean> => {
    if (!current || !workflowId || savingNode) return false;
    setSavingNode(nodeId);
    setError("");
    try {
      const response = await fetch(
        `/api/workflows/${encodeURIComponent(workflowId)}/artifact-roots`,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            base_revision: current.revision,
            roots: { [nodeId]: path },
          }),
        },
      );
      const text = await response.text();
      let data: any = null;
      try {
        data = text ? JSON.parse(text) : null;
      } catch {
        data = null;
      }
      if (!response.ok) {
        if (data?.detail?.current) {
          setState(data.detail.current);
        }
        const detail =
          response.status === 409 && data?.detail?.code === "artifact_root_conflict"
            ? "产物目录配置已被修改，请重新保存。"
            : typeof data?.detail === "string"
              ? data.detail
              : text || `HTTP ${response.status}`;
        throw new Error(detail);
      }
      setState(data);
      return true;
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
      return false;
    } finally {
      setSavingNode(null);
    }
  };

  return { state: current, error, savingNode, setRoot };
}

export function WorkflowArtifactRoots({
  nodes,
  bindings,
  artifactRoots,
  onNodeConfigChanged,
}: {
  nodes: ComputeNode[];
  bindings?: Record<string, string>;
  artifactRoots: ReturnType<typeof useWorkflowArtifactRoots>;
  onNodeConfigChanged?: (nodeId: string) => void;
}) {
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [savedNode, setSavedNode] = useState<string | null>(null);
  const savedRoots = artifactRoots.state?.roots ?? {};

  useEffect(() => {
    setDrafts((prev) => {
      const next: Record<string, string> = {};
      for (const [nodeId, path] of Object.entries(savedRoots)) {
        next[nodeId] = prev[nodeId] ?? path;
      }
      return next;
    });
  }, [artifactRoots.state?.workflow_id, artifactRoots.state?.revision]);

  const logicalByNode = useMemo(() => {
    const map: Record<string, string[]> = {};
    for (const [logical, nodeId] of Object.entries(bindings ?? {})) {
      if (!map[nodeId]) map[nodeId] = [];
      map[nodeId].push(logical);
    }
    return map;
  }, [bindings]);

  const rows = useMemo(() => {
    const byId = new Map<string, ComputeNode>();
    for (const n of nodes) byId.set(n.node_id, n);
    const ids = new Set<string>([...nodes.map((n) => n.node_id), ...Object.keys(savedRoots)]);
    return [...ids]
      .sort((a, b) => {
        const aBound = (logicalByNode[a]?.length ?? 0) > 0 ? 0 : 1;
        const bBound = (logicalByNode[b]?.length ?? 0) > 0 ? 0 : 1;
        if (aBound !== bBound) return aBound - bBound;
        return (byId.get(a)?.node_name ?? a).localeCompare(byId.get(b)?.node_name ?? b);
      })
      .map((nodeId) => ({
        nodeId,
        node: byId.get(nodeId) ?? null,
        logicals: logicalByNode[nodeId] ?? [],
        saved: savedRoots[nodeId] ?? "",
      }));
  }, [nodes, savedRoots, logicalByNode]);

  return (
    <section className="hl-workflow-storage" aria-label="产物存储目录">
      <header className="hl-workflow-devices-heading">
        <strong>产物存储目录</strong>
      </header>
      <p className="hl-workflow-storage-hint">
        仅保存在当前网关，不写入画布配方；仅影响新作业，留空沿用节点默认目录。
      </p>
      {rows.length === 0 && (
        <p className="hl-workflow-storage-hint">暂无在线计算节点。</p>
      )}
      {rows.map(({ nodeId, node, logicals, saved }) => {
        const draft = Object.hasOwn(drafts, nodeId) ? drafts[nodeId] : saved;
        const trimmed = draft.trim();
        const dirty = trimmed !== saved;
        const busy = artifactRoots.savingNode === nodeId;
        const canSet = Boolean(artifactRoots.state && node && node.job_workspace_root !== false);
        const canSave = Boolean(canSet && !busy && dirty && trimmed.length > 0);
        const canClear = Boolean(artifactRoots.state && !busy && saved.length > 0);
        return (
          <div key={nodeId} className="hl-storage-node-row">
            <div className="hl-storage-node-meta">
              <span className="hl-storage-node-name">
                {node ? node.node_name : `${nodeId.slice(0, 8)} · 离线`}
              </span>
              {logicals.length > 0 && (
                <span className="hl-storage-node-badge">{logicals.join(", ")}</span>
              )}
            </div>
            <div className="hl-storage-input-row">
              <input
                type="text"
                aria-label={`产物目录 ${node?.node_name ?? nodeId}`}
                value={draft}
                disabled={!canSet || busy}
                placeholder={node?.workspace_root ? `默认：${node.workspace_root}` : "节点默认目录"}
                onChange={(e) =>
                  setDrafts((prev) => ({ ...prev, [nodeId]: e.target.value }))
                }
                onKeyDown={(e) => {
                  if (e.key === "Enter" && canSave) {
                    e.preventDefault();
                    void artifactRoots.setRoot(nodeId, trimmed).then((ok) => {
                      if (ok) {
                        setDrafts((prev) => ({ ...prev, [nodeId]: trimmed }));
                        setSavedNode(nodeId);
                        onNodeConfigChanged?.(nodeId);
                      }
                    });
                  }
                }}
              />
              <button
                type="button"
                disabled={!canSave}
                onClick={() => {
                  void artifactRoots.setRoot(nodeId, trimmed).then((ok) => {
                    if (ok) {
                      setDrafts((prev) => ({ ...prev, [nodeId]: trimmed }));
                      setSavedNode(nodeId);
                      onNodeConfigChanged?.(nodeId);
                    }
                  });
                }}
              >
                {busy ? "保存中" : "保存"}
              </button>
              {saved && (
                <button
                  type="button"
                  disabled={!canClear}
                  onClick={() => {
                    void artifactRoots.setRoot(nodeId, null).then((ok) => {
                      if (ok) {
                        setDrafts((prev) => {
                          const next = { ...prev };
                          delete next[nodeId];
                          return next;
                        });
                        setSavedNode(nodeId);
                      }
                    });
                  }}
                >
                  恢复默认
                </button>
              )}
            </div>
            {node && node.job_workspace_root === false && (
              <span className="hl-workflow-storage-hint">此节点版本暂不支持按画布指定目录。</span>
            )}
            {savedNode === nodeId && !artifactRoots.error && !dirty && (
              <span className="hl-workflow-storage-ok">
                {saved ? `已生效（新作业）：${saved}` : "已恢复为节点默认目录"}
              </span>
            )}
          </div>
        );
      })}
      {artifactRoots.error && <p role="alert">{artifactRoots.error}</p>}
    </section>
  );
}
