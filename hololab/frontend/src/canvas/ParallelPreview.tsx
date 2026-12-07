import { useLayoutEffect, useState, useSyncExternalStore, type RefObject } from "react";
import { createPortal } from "react-dom";

type State = { selected: HTMLElement[]; active: boolean; limit: boolean };
const empty: State = { selected: [], active: false, limit: false };
const canvases = new WeakMap<Element, ReturnType<typeof createSelection>>();

function createSelection(canvas: Element) {
  let state = empty;
  let opener: HTMLButtonElement | undefined;
  const listeners = new Set<() => void>();
  const update = (next: State) => {
    state = next;
    for (const listener of listeners) listener();
  };
  return {
    canvas,
    read: () => state,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
    toggle(surface: HTMLElement, button: HTMLButtonElement) {
      if (state.active) return;
      opener = button;
      if (state.selected.includes(surface)) {
        update({ selected: state.selected.filter(value => value !== surface), active: false, limit: false });
      } else if (state.selected.length === 4) {
        update({ ...state, limit: true });
      } else {
        update({ selected: [...state.selected, surface], active: false, limit: false });
      }
    },
    remove(surface: HTMLElement) {
      if (!state.selected.includes(surface)) return;
      const selected = state.selected.filter(value => value !== surface);
      update(selected.length < 2 && state.active ? empty : { ...state, selected, limit: false });
    },
    open() {
      if (state.selected.length >= 2 && !document.fullscreenElement && !document.querySelector("[data-preview-maximized]")) {
        update({ ...state, active: true, limit: false });
      }
    },
    close() {
      update(empty);
      opener?.focus({ preventScroll: true });
      opener = undefined;
    },
  };
}

type Selection = ReturnType<typeof createSelection>;
const detached = { read: () => empty, subscribe: () => () => {} };

export function useParallelPreview(surface: RefObject<HTMLDivElement>) {
  const [selection, setSelection] = useState<Selection>();
  const read = selection?.read ?? detached.read;
  const state = useSyncExternalStore(selection?.subscribe ?? detached.subscribe, read, read);
  return { selection, setSelection, state, index: surface.current ? state.selected.indexOf(surface.current) : -1 };
}

export function bindParallelPreview(element: HTMLElement) {
  const canvas = element.closest(".react-flow");
  if (!canvas) return;
  let selection = canvases.get(canvas);
  if (!selection) {
    selection = createSelection(canvas);
    canvases.set(canvas, selection);
  }
  return selection;
}

export function isParallelModifier(event: { metaKey: boolean; ctrlKey: boolean }) {
  return event.metaKey || (!/Mac|iPhone|iPad/i.test(navigator.platform) && event.ctrlKey);
}

export function showPreviewPopover(element: HTMLElement) {
  if (typeof element.showPopover !== "function") return false;
  element.setAttribute("popover", "manual");
  try {
    element.showPopover();
    return element.matches(":popover-open");
  } catch {
    element.removeAttribute("popover");
    return false;
  }
}

export function hidePreviewPopover(element: HTMLElement) {
  if (!element.hasAttribute("popover")) return;
  element.hidePopover();
  element.removeAttribute("popover");
}

export function ParallelPreviewControls({ selection, state }: { selection: Selection; state: State }) {
  const [toolbar, setToolbar] = useState<HTMLDivElement | null>(null);
  useLayoutEffect(() => {
    if (!toolbar) return;
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !document.fullscreenElement && !document.querySelector("[data-preview-maximized]")) {
        event.preventDefault();
        event.stopPropagation();
        selection.close();
      }
    };
    const holdFocus = (event: FocusEvent) => {
      if (!selection.read().active || !(event.target instanceof Node)) return;
      if (toolbar.contains(event.target) || selection.read().selected.some(cell => cell.contains(event.target as Node))) return;
      toolbar.querySelector("button")?.focus({ preventScroll: true });
    };
    const position = () => {
      if (state.active) return;
      const bounds = selection.canvas.getBoundingClientRect();
      toolbar.style.left = `${bounds.left + bounds.width / 2}px`;
      toolbar.style.bottom = `${Math.max(12, window.innerHeight - bounds.bottom + 12)}px`;
      toolbar.style.maxWidth = `${Math.max(0, bounds.width - 16)}px`;
    };
    const resize = new ResizeObserver(position);
    if (!state.active) {
      resize.observe(selection.canvas);
      window.addEventListener("resize", position);
      document.addEventListener("scroll", position, true);
      position();
    }
    document.addEventListener("keydown", escape, true);
    if (state.active) {
      showPreviewPopover(toolbar);
      document.addEventListener("focusin", holdFocus);
      toolbar.querySelector("button")?.focus({ preventScroll: true });
    }
    return () => {
      document.removeEventListener("keydown", escape, true);
      document.removeEventListener("focusin", holdFocus);
      hidePreviewPopover(toolbar);
      resize.disconnect();
      window.removeEventListener("resize", position);
      document.removeEventListener("scroll", position, true);
      toolbar.style.removeProperty("left");
      toolbar.style.removeProperty("bottom");
      toolbar.style.removeProperty("max-width");
    };
  }, [selection, state.active, toolbar]);
  return createPortal(<>{state.active && <div className="hl-parallel-shield" aria-hidden="true" />}
    <div ref={setToolbar} className="hl-parallel-toolbar" data-active={state.active || undefined}
      onClick={event => event.stopPropagation()} onPointerDown={event => event.stopPropagation()}
      onKeyDown={event => event.stopPropagation()} role="group" aria-label="并排预览">
    {state.active
      ? <button type="button" onClick={selection.close}>退出并排预览</button>
      : <>
        <button type="button" disabled={state.selected.length < 2} onClick={() => {
          // Put the toolbar into the top layer before the cells are shown.
          if (toolbar && !document.fullscreenElement && !document.querySelector("[data-preview-maximized]")) {
            showPreviewPopover(toolbar);
          }
          selection.open();
        }}>打开 {state.selected.length} 个viewer</button>
        <button type="button" onClick={selection.close}>取消选取</button>
        <span role="status">{state.limit ? "最多选择 4 个viewer，请先取消一个" :
          state.selected.length < 2 ? "请选择至少 2 个viewer" : ""}</span>
      </>}
  </div></>, document.body);
}
