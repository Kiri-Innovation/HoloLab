import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
import { createPortal } from "react-dom";
import { formatCaseError } from "./caseErrors";

type Entry = { case_id: string; name: string };
type Editor = { id: string | null; name: string };
type DragState = {
  draggedId: string;
  overId: string | null;
  placement: "before" | "after";
};

export function computeReorderedIds(
  ids: string[],
  draggedId: string,
  targetId: string,
  placement: "before" | "after",
): string[] {
  const from = ids.indexOf(draggedId);
  if (from < 0) return ids;
  const remaining = ids.filter(id => id !== draggedId);
  const targetIdx = remaining.indexOf(targetId);
  if (targetIdx < 0) return ids;
  const insertAt = placement === "after" ? targetIdx + 1 : targetIdx;
  remaining.splice(insertAt, 0, draggedId);
  return remaining;
}

export function CaseDropdown({
  rows,
  selected,
  onSelect,
  onRename,
  onCreate,
  onDelete,
  onReorder,
  activeCaseIds,
  connected = true,
}: {
  rows: Entry[];
  selected: string;
  onSelect: (id: string) => void;
  onRename: (id: string, name: string) => Promise<void>;
  onCreate: (name: string) => Promise<boolean>;
  onDelete?: (id: string) => Promise<void>;
  onReorder?: (nextIds: string[], expectedOrder: string[]) => Promise<void>;
  activeCaseIds?: ReadonlySet<string>;
  connected?: boolean;
}) {
  const id = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const popup = useRef<HTMLElement>(null);
  const choices = useRef(new Map<string, HTMLButtonElement>());
  const rowEls = useRef(new Map<string, HTMLLIElement>());
  const [open, setOpen] = useState(false);
  const [editor, setEditor] = useState<Editor | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [drag, setDrag] = useState<DragState | null>(null);
  const dragRef = useRef<DragState | null>(null);
  const rowsRef = useRef(rows);
  rowsRef.current = rows;
  const currentName = rows.find(row => row.case_id === selected)?.name ?? "Default";
  const pendingDeleteRow = confirmDeleteId
    ? rows.find(row => row.case_id === confirmDeleteId) ?? null
    : null;
  const canReorder = Boolean(onReorder) && rows.length > 1;

  const updateDrag = useCallback((next: DragState | null) => {
    dragRef.current = next;
    setDrag(next);
  }, []);

  function dismiss(restoreFocus: boolean) {
    setOpen(false);
    setEditor(null);
    setConfirmDeleteId(null);
    updateDrag(null);
    setError("");
    if (restoreFocus) trigger.current?.focus();
  }

  useLayoutEffect(() => {
    if (!open) return;
    const anchor = trigger.current;
    const toolbar = anchor?.closest(".hl-case-selector");
    const card = popup.current;
    if (!anchor || !toolbar || !card) return;
    const place = () => {
      const rect = toolbar.getBoundingClientRect();
      const gap = Number.parseFloat(getComputedStyle(card).paddingTop);
      const left = Math.max(8, Math.min(rect.left, window.innerWidth - 220));
      const width = Math.min(312, window.innerWidth - left - 8);
      const below = window.innerHeight - rect.bottom - gap - 8;
      const above = rect.top - gap - 8;
      const up = below < 180 && above > below;
      card.style.width = `${width}px`;
      card.style.left = `${left}px`;
      card.style.top = up ? "auto" : `${rect.bottom + gap}px`;
      card.style.bottom = up ? `${window.innerHeight - rect.top + gap}px` : "auto";
      card.style.maxHeight = `${Math.max(0, Math.min(420, up ? above : below))}px`;
    };
    const outside = (event: PointerEvent) => {
      if (dragRef.current) return;
      const target = event.target as Node;
      if (!card.contains(target) && !anchor.contains(target)) {
        setOpen(false);
        setEditor(null);
        setConfirmDeleteId(null);
        setError("");
      }
    };
    place();
    (card.querySelector<HTMLButtonElement>('[aria-current="true"]') ??
      card.querySelector<HTMLButtonElement>("button") ?? card).focus();
    const observer = new ResizeObserver(place);
    observer.observe(anchor);
    observer.observe(toolbar);
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    document.addEventListener("pointerdown", outside);
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
      document.removeEventListener("pointerdown", outside);
    };
  }, [open]);

  // Clear pending delete confirmation if the target case disappeared from rows.
  useEffect(() => {
    if (confirmDeleteId && !rows.some(r => r.case_id === confirmDeleteId)) {
      setConfirmDeleteId(null);
    }
  }, [confirmDeleteId, rows]);

  function closeEditor() {
    const choice = editor?.id ? choices.current.get(editor.id) : null;
    setEditor(null);
    setError("");
    requestAnimationFrame(() => {
      (choice ?? popup.current?.querySelector<HTMLButtonElement>(".hl-case-add"))?.focus();
    });
  }

  function closeDeleteConfirm() {
    const choice = confirmDeleteId ? choices.current.get(confirmDeleteId) : null;
    setConfirmDeleteId(null);
    setError("");
    requestAnimationFrame(() => {
      (choice ?? popup.current?.querySelector<HTMLButtonElement>(".hl-case-choice"))?.focus();
    });
  }

  const commitReorder = useCallback(async (
    nextIds: string[],
    expectedOrder: string[],
    focusCaseId?: string,
  ) => {
    if (!onReorder || saving) return;
    if (
      nextIds.length === expectedOrder.length &&
      nextIds.every((cid, idx) => cid === expectedOrder[idx])
    ) {
      return;
    }
    setSaving(true);
    setError("");
    try {
      await onReorder(nextIds, expectedOrder);
      if (focusCaseId) {
        requestAnimationFrame(() => {
          choices.current.get(focusCaseId)?.focus();
        });
      }
    } catch (err) {
      setError(formatCaseError(err, "reorder", { connected }));
    } finally {
      setSaving(false);
    }
  }, [onReorder, saving, connected]);

  const moveByOffset = useCallback((caseId: string, delta: -1 | 1) => {
    if (!canReorder || saving || editor || confirmDeleteId) return;
    const ids = rowsRef.current.map(r => r.case_id);
    const index = ids.indexOf(caseId);
    const nextIndex = index + delta;
    if (index < 0 || nextIndex < 0 || nextIndex >= ids.length) return;
    const nextIds = [...ids];
    const [moved] = nextIds.splice(index, 1);
    nextIds.splice(nextIndex, 0, moved);
    void commitReorder(nextIds, ids, caseId);
  }, [canReorder, saving, editor, confirmDeleteId, commitReorder]);

  function startPointerDrag(caseId: string, event: ReactPointerEvent<HTMLButtonElement>) {
    if (!canReorder || saving || editor || confirmDeleteId || event.button !== 0) return;
    event.preventDefault();
    event.stopPropagation();
    const startX = event.clientX;
    const startY = event.clientY;
    let started = false;

    const findDropTarget = (clientY: number): { overId: string; placement: "before" | "after" } | null => {
      const currentRows = rowsRef.current;
      let fallback: { overId: string; placement: "before" | "after"; dist: number } | null = null;
      for (const row of currentRows) {
        const el = rowEls.current.get(row.case_id);
        if (!el) continue;
        const rect = el.getBoundingClientRect();
        const mid = rect.top + rect.height / 2;
        if (clientY >= rect.top && clientY <= rect.bottom) {
          return { overId: row.case_id, placement: clientY < mid ? "before" : "after" };
        }
        const dist = clientY < rect.top ? rect.top - clientY : clientY - rect.bottom;
        if (!fallback || dist < fallback.dist) {
          fallback = { overId: row.case_id, placement: clientY < mid ? "before" : "after", dist };
        }
      }
      return fallback ? { overId: fallback.overId, placement: fallback.placement } : null;
    };

    const onMove = (moveEvent: PointerEvent) => {
      if (!started) {
        const dx = moveEvent.clientX - startX;
        const dy = moveEvent.clientY - startY;
        if (Math.hypot(dx, dy) < 4) return;
        started = true;
      }
      const target = findDropTarget(moveEvent.clientY);
      updateDrag({
        draggedId: caseId,
        overId: target?.overId ?? null,
        placement: target?.placement ?? "after",
      });
    };

    const cleanup = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onCancel);
    };

    const onCancel = () => {
      cleanup();
      updateDrag(null);
    };

    const onUp = () => {
      cleanup();
      const finalDrag = dragRef.current;
      updateDrag(null);
      if (!started || !finalDrag?.overId || finalDrag.overId === caseId) return;
      const expected = rowsRef.current.map(r => r.case_id);
      const nextIds = computeReorderedIds(expected, caseId, finalDrag.overId, finalDrag.placement);
      void commitReorder(nextIds, expected, caseId);
    };

    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onCancel);
  }

  function onKeys(event: KeyboardEvent<HTMLElement>) {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      if (dragRef.current) {
        updateDrag(null);
        return;
      }
      if (saving) return;
      if (confirmDeleteId) closeDeleteConfirm();
      else if (editor) closeEditor();
      else dismiss(true);
      return;
    }
    if (editor || confirmDeleteId) return;
    if (event.altKey && (event.key === "ArrowUp" || event.key === "ArrowDown")) {
      const activeEl = document.activeElement as HTMLElement | null;
      const rowEl = activeEl?.closest<HTMLLIElement>("[data-case-id]");
      const rowCaseId = rowEl?.dataset.caseId;
      if (rowCaseId && canReorder) {
        event.preventDefault();
        event.stopPropagation();
        moveByOffset(rowCaseId, event.key === "ArrowUp" ? -1 : 1);
      }
      return;
    }
    if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
    const buttons = Array.from(choices.current.values());
    const index = buttons.indexOf(document.activeElement as HTMLButtonElement);
    const next = event.key === "Home" ? 0 : event.key === "End" ? buttons.length - 1
      : event.key === "ArrowDown" ? Math.min(index + 1, buttons.length - 1)
      : Math.max(index < 0 ? buttons.length - 1 : index - 1, 0);
    event.preventDefault();
    event.stopPropagation();
    buttons[next]?.focus();
  }

  async function save(event: FormEvent) {
    event.preventDefault();
    if (!editor || saving) return;
    const name = editor.name.trim();
    if (!name) { setError("请输入 Case 名称"); return; }
    setSaving(true);
    setError("");
    try {
      if (editor.id === null) {
        if (await onCreate(name)) dismiss(true);
      } else {
        await onRename(editor.id, name);
        closeEditor();
      }
    } catch (err) {
      setError(formatCaseError(err, editor.id === null ? "create" : "rename", { connected }));
    } finally {
      setSaving(false);
    }
  }

  async function confirmDelete() {
    if (!onDelete || !pendingDeleteRow || saving) return;
    const targetId = pendingDeleteRow.case_id;
    setSaving(true);
    setError("");
    try {
      await onDelete(targetId);
      setConfirmDeleteId(null);
      requestAnimationFrame(() => {
        const remaining = Array.from(choices.current.values());
        (remaining[0] ?? popup.current?.querySelector<HTMLButtonElement>(".hl-case-add"))?.focus();
      });
    } catch (err) {
      setError(formatCaseError(err, "delete", { connected }));
    } finally {
      setSaving(false);
    }
  }

  function deleteBlockReason(row: Entry): string | null {
    if (row.case_id === "default") return "默认 Case 不可删除";
    if (rows.length <= 1) return "至少保留一个可见 Case";
    if (activeCaseIds?.has(row.case_id)) return "运行中的 Case 不可删除";
    return null;
  }

  return <>
    <button ref={trigger} type="button" className="hl-case-trigger hl-button--ghost" aria-label="当前 Case"
      title={currentName} aria-haspopup="dialog" aria-expanded={open} aria-controls={open ? id : undefined}
      onClick={() => open ? dismiss(true) : setOpen(true)}
      onKeyDown={event => {
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          event.preventDefault();
          event.stopPropagation();
          setOpen(true);
        }
      }}>
      <span>{currentName}</span>
      <svg aria-hidden="true" width="14" height="14" viewBox="0 0 16 16" fill="none"
        stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
        <path d="m4 6 4 4 4-4" />
      </svg>
    </button>
    {open && createPortal(<section ref={popup} id={id} role="dialog" aria-label="Cases"
      className="hl-enum-options hl-case-dropdown nodrag nopan nowheel" tabIndex={-1}
      onKeyDown={onKeys} onPointerDown={event => event.stopPropagation()}>
      <ul className="hl-case-dropdown-list">
        {rows.map(row => {
          const delReason = deleteBlockReason(row);
          const isDragging = drag?.draggedId === row.case_id;
          const dropPos = drag && drag.overId === row.case_id && drag.draggedId !== row.case_id
            ? drag.placement
            : undefined;
          return <li key={row.case_id}
            ref={el => {
              if (el) rowEls.current.set(row.case_id, el);
              else rowEls.current.delete(row.case_id);
            }}
            className="hl-case-dropdown-row"
            data-case-id={row.case_id}
            data-selected={row.case_id === selected}
            data-dragging={isDragging || undefined}
            data-drop-position={dropPos}>
            {canReorder && <button type="button"
              className="hl-icon-button hl-button--ghost hl-case-drag-handle"
              aria-label={`拖拽调整 Case ${row.name} 顺序`}
              aria-keyshortcuts="Alt+ArrowUp Alt+ArrowDown"
              title="拖拽排序（或按 Alt+↑ / Alt+↓）"
              disabled={saving || Boolean(editor) || Boolean(confirmDeleteId)}
              onPointerDown={event => startPointerDrag(row.case_id, event)}>
              <svg aria-hidden="true" width="12" height="14" viewBox="0 0 12 14" fill="currentColor">
                <circle cx="3.5" cy="3" r="1.1" /><circle cx="8.5" cy="3" r="1.1" />
                <circle cx="3.5" cy="7" r="1.1" /><circle cx="8.5" cy="7" r="1.1" />
                <circle cx="3.5" cy="11" r="1.1" /><circle cx="8.5" cy="11" r="1.1" />
              </svg>
            </button>}
            <button type="button" className="hl-case-choice" title={row.name}
              aria-keyshortcuts={canReorder ? "Alt+ArrowUp Alt+ArrowDown" : undefined}
              ref={button => {
                if (button) choices.current.set(row.case_id, button);
                else choices.current.delete(row.case_id);
              }}
              aria-current={row.case_id === selected || undefined} disabled={saving}
              onClick={() => { onSelect(row.case_id); dismiss(true); }}>
              <span aria-hidden="true">{row.case_id === selected ? "✓" : ""}</span><span>{row.name}</span>
            </button>
            <button type="button" className="hl-icon-button hl-button--ghost hl-case-edit"
              aria-label={`编辑 Case ${row.name}`} title="编辑名称" disabled={saving}
              onClick={() => {
                setConfirmDeleteId(null);
                setEditor({ id: row.case_id, name: row.name });
                setError("");
              }}>
              <svg aria-hidden="true" width="14" height="14" viewBox="0 0 16 16" fill="none"
                stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round">
                <path d="m3 11-.5 2.5 2.5-.5 7.7-7.7-2-2L3 11Zm6.5-6.5 2 2" />
              </svg>
            </button>
            {onDelete && <button type="button" className="hl-icon-button hl-button--ghost hl-case-delete"
              aria-label={`删除 Case ${row.name}`}
              title={delReason ?? "移除 Case（保留运行历史，可恢复）"}
              disabled={saving || Boolean(delReason)}
              onClick={() => {
                setEditor(null);
                setConfirmDeleteId(row.case_id);
                setError("");
              }}>
              <svg aria-hidden="true" width="14" height="14" viewBox="0 0 16 16" fill="none"
                stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round">
                <path d="M2.5 4.5h11M6 4.5V3a1 1 0 0 1 1-1h2a1 1 0 0 1 1 1v1.5M4.5 4.5l.6 8.2a1 1 0 0 0 1 .9h3.8a1 1 0 0 0 1-.9l.6-8.2" />
              </svg>
            </button>}
          </li>;
        })}
      </ul>
      <div className="hl-case-dropdown-footer">
        <button type="button" className="hl-case-add" disabled={saving || !rows.length}
          onClick={() => {
            setConfirmDeleteId(null);
            setEditor({ id: null, name: "" });
            setError("");
          }}>
          <svg aria-hidden="true" width="14" height="14" viewBox="0 0 16 16" fill="none"
            stroke="currentColor" strokeWidth="1.5" strokeLinecap="round">
            <path d="M8 3.5v9m-4.5-4.5h9" />
          </svg>
          <span>新建 Case</span>
        </button>
        {editor && <form key={editor.id ?? "new"} onSubmit={save}>
          <input aria-label="Case 名称" value={editor.name} maxLength={100} autoFocus
            onChange={event => setEditor({ ...editor, name: event.target.value })} disabled={saving} />
          <button type="submit" disabled={saving}>{editor.id ? "保存" : "创建"}</button>
          <button type="button" onClick={closeEditor} disabled={saving}>取消</button>
        </form>}
        {pendingDeleteRow && <div className="hl-case-delete-confirm" role="region" aria-label="确认删除 Case">
          <p>移除「{pendingDeleteRow.name}」？历史运行与产物将保留并可恢复。</p>
          <div className="hl-case-delete-confirm-actions">
            <button type="button" className="hl-case-confirm-delete" disabled={saving}
              autoFocus onClick={() => void confirmDelete()}>确认删除</button>
            <button type="button" disabled={saving} onClick={closeDeleteConfirm}>取消</button>
          </div>
        </div>}
        {error && <p role="alert">{error}</p>}
      </div>
    </section>, document.body)}
  </>;
}
