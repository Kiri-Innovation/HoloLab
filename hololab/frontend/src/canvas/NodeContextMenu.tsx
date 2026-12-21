import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import type { CasePreviewNodes, CasePreviewRole } from "../wire";
import { CASE_PREVIEW_ROLES, CASE_PREVIEW_LABELS } from "./casePreviewRoles";

export type NodeMenuPosition = { x: number; y: number };

export function NodeContextMenu({
  position,
  canRun,
  running,
  hasPack,
  onClose,
  onDelete,
  onDuplicate,
  onCreatePortalOutput,
  onLocatePortalInput,
  onReplace,
  onRun,
  onRefreshVisualizations,
  canRefreshVisualizations,
  packHref,
  nodeId,
  casePreviewNodes,
  onToggleCasePreview,
}: {
  position: NodeMenuPosition;
  canRun: boolean;
  running: boolean;
  hasPack: boolean;
  onClose: () => void;
  onDelete: () => void;
  onDuplicate: () => void;
  onCreatePortalOutput?: () => void;
  onLocatePortalInput?: () => void;
  onReplace?: () => void;
  onRun?: () => void;
  onRefreshVisualizations?: () => Promise<void>;
  canRefreshVisualizations?: boolean;
  packHref?: string;
  nodeId?: string;
  casePreviewNodes?: CasePreviewNodes;
  onToggleCasePreview?: (role: CasePreviewRole) => void;
}) {
  const menu = useRef<HTMLDivElement>(null);
  const priorFocus = useRef<HTMLElement | null>(document.activeElement instanceof HTMLElement ? document.activeElement : null);
  const pointerStartedOutside = useRef(false);
  const id = useId();
  const left = Math.max(8, Math.min(position.x, window.innerWidth - 208));
  const top = Math.max(8, Math.min(position.y, window.innerHeight - (onToggleCasePreview ? 344 : 272)));
  const [refreshing, setRefreshing] = useState(false);

  useEffect(() => {
    menu.current?.querySelector<HTMLElement>("button:not(:disabled), a[role=menuitem]")?.focus();
    const outsideDown = (event: PointerEvent) => {
      pointerStartedOutside.current = !menu.current?.contains(event.target as Node);
    };
    const outsideUp = (event: PointerEvent) => {
      if (pointerStartedOutside.current && !menu.current?.contains(event.target as Node)) onClose();
      pointerStartedOutside.current = false;
    };
    const key = (event: KeyboardEvent) => {
      if (event.key === "Escape") { event.preventDefault(); event.stopImmediatePropagation(); onClose(); return; }
      if (event.key === "Tab") { event.preventDefault(); onClose(); return; }
      if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      const items = Array.from(menu.current?.querySelectorAll<HTMLElement>("button:not(:disabled), a[role=menuitem]") ?? []);
      const current = items.indexOf(document.activeElement as HTMLElement);
      const next = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1 : (current + (event.key === "ArrowUp" ? -1 : 1) + items.length) % items.length;
      items[next]?.focus();
    };
    const dismiss = () => onClose();
    window.addEventListener("pointerdown", outsideDown, true);
    window.addEventListener("pointerup", outsideUp, true);
    window.addEventListener("keydown", key, true);
    window.addEventListener("resize", dismiss);
    window.addEventListener("scroll", dismiss, true);
    return () => {
      window.removeEventListener("pointerdown", outsideDown, true);
      window.removeEventListener("pointerup", outsideUp, true);
      window.removeEventListener("keydown", key, true);
      window.removeEventListener("resize", dismiss);
      window.removeEventListener("scroll", dismiss, true);
      priorFocus.current?.focus();
    };
  }, [onClose]);

  const action = (callback: () => void) => () => { onClose(); callback(); };
  const refresh = async () => {
    if (!onRefreshVisualizations || refreshing) return;
    setRefreshing(true);
    try {
      await onRefreshVisualizations();
    } finally {
      onClose();
    }
  };
  return createPortal(
    <div ref={menu} id={id} role="menu" aria-label="节点操作" className="hl-node-context-menu" style={{ left, top }} onContextMenu={event => event.preventDefault()}>
      {onCreatePortalOutput && <button role="menuitem" type="button" onClick={action(onCreatePortalOutput)}>创建传送门出口</button>}
      {onLocatePortalInput && <button role="menuitem" type="button" onClick={action(onLocatePortalInput)}>定位到传送门入口</button>}
      <button role="menuitem" type="button" onClick={action(onDuplicate)}>创建副本</button>
      {onReplace && <button role="menuitem" type="button" onClick={action(onReplace)}>替换为算法…</button>}
      {onRun && <button role="menuitem" type="button" disabled={!canRun} title={hasPack ? undefined : "算法未安装，无法运行"} onClick={action(onRun)}>{running ? "停止运行" : "运行"}</button>}
      {onRefreshVisualizations && <button role="menuitem" type="button" disabled={!canRefreshVisualizations || refreshing} title={canRefreshVisualizations ? undefined : "该节点尚无可刷新的结果"} onClick={() => { void refresh().catch(() => {}); }}>{refreshing ? "刷新中…" : "刷新结果可视化"}</button>}
      {packHref && <a role="menuitem" href={packHref} target="_blank" rel="noopener" onClick={onClose}>在包管理器里查看</a>}
      {onToggleCasePreview && CASE_PREVIEW_ROLES.map(role => {
        const marked = casePreviewNodes?.[role] === nodeId;
        return <button key={role} role="menuitemcheckbox" aria-checked={marked} type="button"
          onClick={action(() => onToggleCasePreview(role))}>
          {marked ? "取消" : "标记为"}{CASE_PREVIEW_LABELS[role]}
        </button>;
      })}
      <div role="separator" className="hl-node-context-menu-separator" />
      <button role="menuitem" type="button" className="hl-node-context-menu-danger" onClick={action(onDelete)}>删除</button>
    </div>,
    document.body,
  );
}
