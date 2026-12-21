import { useId, useLayoutEffect, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import { createPortal } from "react-dom";
import { formatCaseError } from "./caseErrors";

type Entry = { case_id: string; name: string };
type Editor = { id: string | null; name: string };

export function CaseDropdown({ rows, selected, onSelect, onRename, onCreate, connected = true }: {
  rows: Entry[];
  selected: string;
  onSelect: (id: string) => void;
  onRename: (id: string, name: string) => Promise<void>;
  onCreate: (name: string) => Promise<boolean>;
  connected?: boolean;
}) {
  const id = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const popup = useRef<HTMLElement>(null);
  const choices = useRef(new Map<string, HTMLButtonElement>());
  const [open, setOpen] = useState(false);
  const [editor, setEditor] = useState<Editor | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const currentName = rows.find(row => row.case_id === selected)?.name ?? "Default";

  function dismiss(restoreFocus: boolean) {
    setOpen(false);
    setEditor(null);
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
      const left = Math.max(8, Math.min(rect.left, window.innerWidth - 188));
      const width = Math.min(264, window.innerWidth - left - 8);
      const below = window.innerHeight - rect.bottom - gap - 8;
      const above = rect.top - gap - 8;
      const up = below < 180 && above > below;
      card.style.width = `${width}px`;
      card.style.left = `${left}px`;
      card.style.top = up ? "auto" : `${rect.bottom + gap}px`;
      card.style.bottom = up ? `${window.innerHeight - rect.top + gap}px` : "auto";
      card.style.maxHeight = `${Math.max(0, Math.min(380, up ? above : below))}px`;
    };
    const outside = (event: PointerEvent) => {
      const target = event.target as Node;
      if (!card.contains(target) && !anchor.contains(target)) {
        setOpen(false);
        setEditor(null);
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

  function closeEditor() {
    const choice = editor?.id ? choices.current.get(editor.id) : null;
    setEditor(null);
    setError("");
    requestAnimationFrame(() => {
      (choice ?? popup.current?.querySelector<HTMLButtonElement>(".hl-case-add"))?.focus();
    });
  }

  function onKeys(event: KeyboardEvent<HTMLElement>) {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      if (saving) return;
      if (editor) closeEditor();
      else dismiss(true);
      return;
    }
    if (editor || !["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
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
        {rows.map(row => <li key={row.case_id} className="hl-case-dropdown-row" data-selected={row.case_id === selected}>
          <button type="button" className="hl-case-choice" title={row.name}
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
            onClick={() => { setEditor({ id: row.case_id, name: row.name }); setError(""); }}>
            <svg aria-hidden="true" width="14" height="14" viewBox="0 0 16 16" fill="none"
              stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round">
              <path d="m3 11-.5 2.5 2.5-.5 7.7-7.7-2-2L3 11Zm6.5-6.5 2 2" />
            </svg>
          </button>
        </li>)}
      </ul>
      <div className="hl-case-dropdown-footer">
        <button type="button" className="hl-case-add" disabled={saving || !rows.length}
          onClick={() => { setEditor({ id: null, name: "" }); setError(""); }}>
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
        {error && <p role="alert">{error}</p>}
      </div>
    </section>, document.body)}
  </>;
}
