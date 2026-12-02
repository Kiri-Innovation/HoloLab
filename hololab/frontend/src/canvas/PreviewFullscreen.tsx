import { useCallback, useLayoutEffect, useRef, useState, type CSSProperties, type KeyboardEvent as ReactKeyboardEvent, type MouseEvent as ReactMouseEvent, type ReactNode } from "react";
import "./previewFullscreen.css";
import { connectPreviewFullscreenFrames } from "./previewFullscreenFrames";
import { bindParallelPreview, hidePreviewPopover, isParallelModifier, ParallelPreviewControls, showPreviewPopover, useParallelPreview } from "./ParallelPreview";
import { PreviewParallelContext, PreviewFullscreenContext } from "./PreviewFullscreenContext";

const enterLabel = "全屏预览";
const exitLabel = "退出全屏";

const previewModeEvent = "hololab-preview-mode";
const nativeTimeoutMs = 1000;
const maximizedAncestors = new WeakMap<HTMLDivElement, HTMLElement[]>();

function setViewportMode(element: HTMLDivElement, mode: "dialog" | "css" | null) {
  const previous = element.getAttribute("data-preview-maximized");
  if (previous === mode) return;
  if (previous === "css") {
    for (const parent of maximizedAncestors.get(element) ?? []) {
      parent.removeAttribute("data-preview-maximized-ancestor");
    }
    maximizedAncestors.delete(element);
  }
  if (mode === "css") {
    // A transformed canvas ancestor otherwise becomes the fixed-position
    // containing block. Release clipping and stacking only during this fallback.
    const ancestors: HTMLElement[] = [];
    for (let parent = element.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
      parent.setAttribute("data-preview-maximized-ancestor", "");
      ancestors.push(parent);
    }
    maximizedAncestors.set(element, ancestors);
  }
  if (mode) element.setAttribute("data-preview-maximized", mode);
  else element.removeAttribute("data-preview-maximized");
  element.dispatchEvent(new Event(previewModeEvent));
}

export function usePreviewFullscreen() {
  const surface = useRef<HTMLDivElement>(null);
  const parallel = useParallelPreview(surface);
  const dialog = useRef<HTMLDialogElement>(null);
  const attempt = useRef<object | null>(null);
  const slot = useRef<HTMLDivElement>(null);
  const opener = useRef<HTMLButtonElement | null>(null);
  const [unavailable, setUnavailable] = useState(false);

  const enter = async (button: HTMLButtonElement) => {
    const element = surface.current;
    const layoutSlot = slot.current;
    const modal = dialog.current;
    if (parallel.state.active || !element || !modal || !layoutSlot || !element.hasAttribute("data-preview-fullscreen-available")
      || document.fullscreenElement || layoutSlot.style.height) return;
    // The top layer removes the surface from normal layout. Preserve the
    // node's dimensions so React Flow keeps the canvas and edges in place.
    layoutSlot.style.height = getComputedStyle(layoutSlot).height;
    opener.current = button;
    setUnavailable(false);
    const entry = {};
    attempt.current = entry;
    const stillAvailable = () => attempt.current === entry && element.isConnected
      && element.hasAttribute("data-preview-fullscreen-available");
    if (document.fullscreenEnabled && element.requestFullscreen) {
      let timeout = 0;
      try {
        const native = element.requestFullscreen();
        void native.then(() => {
          // Hosts can resolve after the viewport fallback has already opened.
          if (document.fullscreenElement === element && (!attempt.current || element.hasAttribute("data-preview-maximized")
            || !element.hasAttribute("data-preview-fullscreen-available"))) {
            return document.exitFullscreen();
          }
        }).catch(() => {});
        await Promise.race([
          native,
          new Promise<void>(resolve => { timeout = window.setTimeout(resolve, nativeTimeoutMs); }),
        ]);
        if (document.fullscreenElement === element && stillAvailable()) return;
      } catch {
        // Denied permissions or unavailable native UI both use the viewport.
      } finally {
        window.clearTimeout(timeout);
      }
    }
    if (!stillAvailable()) return;
    try {
      if (typeof modal.showModal === "function") {
        modal.showModal();
        if (modal.open) {
          setViewportMode(element, "dialog");
          return;
        }
      }
    } catch {
      // Some embedding environments also restrict the modal top layer.
    }
    setViewportMode(element, "css");
    const rect = element.getBoundingClientRect();
    if (rect.width < document.documentElement.clientWidth - 2
      || rect.height < document.documentElement.clientHeight - 2) {
      setViewportMode(element, null);
      setUnavailable(true);
    }
  };

  return { surface, dialog, slot, opener, attempt, enter, unavailable, parallel };
}

type Fullscreen = ReturnType<typeof usePreviewFullscreen>;

export function PreviewFullscreenButton({ fullscreen }: { fullscreen: Fullscreen }) {
  const label = fullscreen.unavailable ? "浏览器不支持全屏预览" : enterLabel;
  const { parallel, surface } = fullscreen;
  const choose = (button: HTMLButtonElement) => {
    if (surface.current && !surface.current.querySelector("[data-preview-load-failed]")) {
      parallel.selection?.toggle(surface.current, button);
    }
  };
  return <FullscreenButton label={label} pressed={parallel.selection ? parallel.index >= 0 : undefined}
    onClick={(button, event) => {
      if (parallel.selection && isParallelModifier(event)) choose(button);
      else void fullscreen.enter(button);
    }}
    onKeyDown={event => {
      if (!parallel.selection || !isParallelModifier(event) || (event.key !== "Enter" && event.key !== " ")) return;
      event.preventDefault();
      event.stopPropagation();
      if (!event.repeat) choose(event.currentTarget);
    }} />;
}

function FullscreenButton({ label, exit = false, pressed, onClick, onKeyDown }: {
  label: string;
  exit?: boolean;
  pressed?: boolean;
  onKeyDown?: (event: ReactKeyboardEvent<HTMLButtonElement>) => void;
  onClick: (button: HTMLButtonElement, event: ReactMouseEvent<HTMLButtonElement>) => void;
}) {
  return <button type="button" className="nodrag nopan hl-icon-button hl-button--ghost hl-node-footer-action"
    aria-label={label} aria-pressed={pressed} data-tooltip={label} title={label} onKeyDown={onKeyDown}
    onClick={event => {
      event.stopPropagation();
      onClick(event.currentTarget, event);
    }}>
    <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d={exit
        ? "M4 9h5V4m11 5h-5V4M4 15h5v5m11-5h-5v5"
        : "M9 4H4v5m11-5h5v5M4 15v5h5m11-5v5h-5"} />
    </svg>
  </button>;
}

export function PreviewFullscreenSurface({ fullscreen, available, children }: {
  fullscreen: Fullscreen;
  available: boolean;
  children: ReactNode;
}) {
  const { surface, dialog, slot, opener, attempt, parallel } = fullscreen;
  const { selection, setSelection, state, index } = parallel;
  const isParallel = available && state.active && index >= 0;

  useLayoutEffect(() => {
    const element = surface.current;
    if (!element || !available) {
      setSelection(undefined);
      return;
    }
    const scope = bindParallelPreview(element);
    setSelection(scope);
    if (!scope) return;
    const failure = () => {
      if (element.querySelector("[data-preview-load-failed]")) scope.remove(element);
    };
    const observer = new MutationObserver(failure);
    observer.observe(element, { childList: true, subtree: true, attributes: true, attributeFilter: ["data-preview-load-failed"] });
    return () => {
      observer.disconnect();
      scope.remove(element);
    };
  }, [available, setSelection, surface]);

  useLayoutEffect(() => {
    const element = surface.current;
    const layoutSlot = slot.current;
    if (!element || !layoutSlot || !isParallel || !selection) return;
    layoutSlot.style.height = getComputedStyle(layoutSlot).height;
    element.setAttribute("data-preview-parallel", "");
    const topLayer = showPreviewPopover(element);
    const ancestors: HTMLElement[] = [];
    if (!topLayer) {
      for (let parent = element.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
        parent.setAttribute("data-preview-parallel-ancestor", "");
        ancestors.push(parent);
      }
    }
    element.dispatchEvent(new Event(previewModeEvent));
    return () => {
      hidePreviewPopover(element);
      element.removeAttribute("data-preview-parallel");
      for (const ancestor of ancestors) {
        if (!ancestor.querySelector("[data-preview-parallel]:not([popover])")) {
          ancestor.removeAttribute("data-preview-parallel-ancestor");
        }
      }
      layoutSlot.style.height = "";
      element.dispatchEvent(new Event(previewModeEvent));
    };
  }, [isParallel, selection, slot, surface]);
  const [isFullscreen, setIsFullscreen] = useState(false);
  const frameState = useRef<ReturnType<typeof connectPreviewFullscreenFrames> | null>(null);
  useLayoutEffect(() => {
    const element = surface.current;
    if (!element) return;
    const channel = connectPreviewFullscreenFrames(element, () => readPreviewState(element));
    frameState.current = channel;
    return () => {
      if (isPreviewFullscreen(element)) channel.update(false, false);
      channel.disconnect();
      frameState.current = null;
    };
  }, [surface]);
  const restoreFocus = useCallback(() => {
    opener.current?.focus({ preventScroll: true });
    opener.current = null;
  }, [opener]);
  const close = useCallback((element: HTMLDivElement | null = surface.current, modal = dialog.current) => {
    if (!element) return;
    attempt.current = null;
    if (document.fullscreenElement === element) {
      void document.exitFullscreen().catch(() => {});
    }
    if (modal?.open) modal.close();
    setViewportMode(element, null);
  }, [attempt, dialog, surface]);

  useLayoutEffect(() => {
    const element = surface.current;
    const layoutSlot = slot.current;
    const modal = dialog.current;
    if (!element || !modal || !layoutSlot || !available) return;
    const focusExit = () => {
      element.querySelector<HTMLButtonElement>(".hl-preview-fullscreen-exit button")?.focus({ preventScroll: true });
    };
    const holdFocus = (event: FocusEvent) => {
      if (!element.contains(event.target as Node)) focusExit();
    };
    let active = false;
    const onEscape = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || !isPreviewFullscreen(element)
        || (document.fullscreenElement && document.fullscreenElement !== element)) return;
      event.preventDefault();
      event.stopPropagation();
      if (element.hasAttribute("data-preview-parallel")) selection?.close();
      else close(element);
    };
    const frameDocuments = new Map<HTMLIFrameElement, Document>();
    const attachFrame = (frame: HTMLIFrameElement) => {
      const previous = frameDocuments.get(frame);
      previous?.removeEventListener("keydown", onEscape, true);
      previous?.removeEventListener("load", onLoad, true);
      frameDocuments.delete(frame);
      // Cross-origin and opaque sandboxed frames own their keyboard events.
      const inner = frame.contentDocument;
      if (!inner) return;
      inner.addEventListener("keydown", onEscape, true);
      inner.addEventListener("load", onLoad, true);
      frameDocuments.set(frame, inner);
      inner.querySelectorAll("iframe").forEach(attachFrame);
    };
    const onLoad = (event: Event) => {
      if (active && (event.target as Element | null)?.localName === "iframe") attachFrame(event.target as HTMLIFrameElement);
    };
    const detachFrames = () => {
      for (const inner of frameDocuments.values()) {
        inner.removeEventListener("keydown", onEscape, true);
        inner.removeEventListener("load", onLoad, true);
      }
      frameDocuments.clear();
    };
    const sync = () => {
      const next = isPreviewFullscreen(element);
      if (next === active) return;
      active = next;
      setIsFullscreen(active);
      const parallel = element.hasAttribute("data-preview-parallel");
      frameState.current?.update(active, parallel);
      element.classList.toggle("nowheel", active);
      element.classList.toggle("nopan", active);
      element.classList.toggle("nodrag", active);
      if (active) {
        if (!parallel) document.addEventListener("focusin", holdFocus);
        element.querySelectorAll("iframe").forEach(attachFrame);
        if (!parallel) focusExit();
      } else {
        document.removeEventListener("focusin", holdFocus);
        detachFrames();
        attempt.current = null;
        layoutSlot.style.height = "";
        restoreFocus();
      }
    };
    // XYFlow intentionally allows middle-button pan even on nopan nodes.
    const onMiddleDown = (event: MouseEvent) => {
      if (active && event.button === 1) event.stopPropagation();
    };
    element.addEventListener("mousedown", onMiddleDown);
    const onCancel = (event: Event) => {
      event.preventDefault();
      close(element);
    };
    modal.addEventListener("cancel", onCancel);
    element.addEventListener(previewModeEvent, sync);
    element.addEventListener("load", onLoad, true);
    element.addEventListener("keydown", onEscape);
    element.addEventListener("fullscreenchange", sync);
    sync();
    return () => {
      document.removeEventListener("focusin", holdFocus);
      element.removeEventListener("mousedown", onMiddleDown);
      modal.removeEventListener("cancel", onCancel);
      element.removeEventListener(previewModeEvent, sync);
      element.removeEventListener("load", onLoad, true);
      element.removeEventListener("keydown", onEscape);
      element.removeEventListener("fullscreenchange", sync);
      detachFrames();
      if (active) frameState.current?.update(false, false);
      close(element, modal);
      layoutSlot.style.height = "";
      element.classList.remove("nowheel", "nopan", "nodrag");
      if (active) {
        setIsFullscreen(false);
        restoreFocus();
      }
    };
  }, [attempt, available, close, dialog, restoreFocus, selection, slot, surface]);

  const columns = state.selected.length === 4 ? 2 : state.selected.length;
  return <div ref={slot}>
    <dialog ref={dialog} className="hl-preview-dialog" aria-label={enterLabel}>
      {available && index === 0 && selection && <ParallelPreviewControls selection={selection} state={state} />}
      <div ref={surface} tabIndex={-1} className="hl-preview-surface"
        data-preview-candidate={index >= 0 && !state.active ? "" : undefined}
        data-preview-parallel-row={isParallel && state.selected.length < 4 ? "" : undefined}
        style={isParallel ? {
          "--index": index, "--count": state.selected.length, "--columns": columns,
          "--rows": Math.ceil(state.selected.length / columns), "--row": Math.floor(index / columns), "--column": index % columns,
        } as CSSProperties : undefined}
        data-preview-fullscreen-available={available ? "" : undefined}
        onClick={event => { if (isPreviewFullscreen(event.currentTarget)) event.stopPropagation(); }}
        onKeyDown={event => { if (isPreviewFullscreen(event.currentTarget)) event.stopPropagation(); }}
        onContextMenu={event => { if (isPreviewFullscreen(event.currentTarget)) event.stopPropagation(); }}>
        <div className="hl-preview-fullscreen-exit"><FullscreenButton label={exitLabel} exit onClick={() => close()} /></div>
        <PreviewFullscreenContext.Provider value={isFullscreen || isParallel}>
          <PreviewParallelContext.Provider value={isParallel}>{children}</PreviewParallelContext.Provider>
        </PreviewFullscreenContext.Provider>
      </div>
    </dialog>
  </div>;
}

export function isPreviewFullscreen(target: Element) {
  return Boolean(target.closest(".hl-preview-surface:is(:fullscreen, [data-preview-maximized], [data-preview-parallel])"));
}

function readPreviewState(element: HTMLElement) {
  return { isFullscreen: isPreviewFullscreen(element), isParallelPreview: element.hasAttribute("data-preview-parallel") };
}
