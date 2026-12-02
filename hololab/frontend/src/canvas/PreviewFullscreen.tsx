import { useCallback, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import "./previewFullscreen.css";
import { connectPreviewFullscreenFrames } from "./previewFullscreenFrames";
import { PreviewFullscreenContext } from "./PreviewFullscreenContext";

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
  const dialog = useRef<HTMLDialogElement>(null);
  const attempt = useRef<object | null>(null);
  const slot = useRef<HTMLDivElement>(null);
  const opener = useRef<HTMLButtonElement | null>(null);
  const [unavailable, setUnavailable] = useState(false);

  const enter = async (button: HTMLButtonElement) => {
    const element = surface.current;
    const layoutSlot = slot.current;
    const modal = dialog.current;
    if (!element || !modal || !layoutSlot || !element.hasAttribute("data-preview-fullscreen-available")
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

  return { surface, dialog, slot, opener, attempt, enter, unavailable };
}

type Fullscreen = ReturnType<typeof usePreviewFullscreen>;

export function PreviewFullscreenButton({ fullscreen }: { fullscreen: Fullscreen }) {
  const label = fullscreen.unavailable ? "浏览器不支持全屏预览" : enterLabel;
  return <FullscreenButton label={label} onClick={fullscreen.enter} />;
}

function FullscreenButton({ label, exit = false, onClick }: {
  label: string;
  exit?: boolean;
  onClick: (button: HTMLButtonElement) => void;
}) {
  return <button type="button" className="nodrag nopan hl-icon-button hl-button--ghost hl-node-footer-action"
    aria-label={label} data-tooltip={label} title={label}
    onClick={event => {
      event.stopPropagation();
      onClick(event.currentTarget);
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
  const { surface, dialog, slot, opener, attempt } = fullscreen;
  const [isFullscreen, setIsFullscreen] = useState(false);
  const frameState = useRef<ReturnType<typeof connectPreviewFullscreenFrames> | null>(null);
  useLayoutEffect(() => {
    const element = surface.current;
    if (!element) return;
    const channel = connectPreviewFullscreenFrames(element, () => isPreviewFullscreen(element));
    frameState.current = channel;
    return () => {
      if (isPreviewFullscreen(element)) channel.update(false);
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
      close(element);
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
      frameState.current?.update(active);
      element.classList.toggle("nowheel", active);
      element.classList.toggle("nopan", active);
      element.classList.toggle("nodrag", active);
      if (active) {
        document.addEventListener("focusin", holdFocus);
        element.querySelectorAll("iframe").forEach(attachFrame);
        focusExit();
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
    return () => {
      document.removeEventListener("focusin", holdFocus);
      element.removeEventListener("mousedown", onMiddleDown);
      modal.removeEventListener("cancel", onCancel);
      element.removeEventListener(previewModeEvent, sync);
      element.removeEventListener("load", onLoad, true);
      element.removeEventListener("keydown", onEscape);
      element.removeEventListener("fullscreenchange", sync);
      detachFrames();
      if (active) frameState.current?.update(false);
      close(element, modal);
      layoutSlot.style.height = "";
      element.classList.remove("nowheel", "nopan", "nodrag");
      if (active) {
        setIsFullscreen(false);
        restoreFocus();
      }
    };
  }, [attempt, available, close, dialog, restoreFocus, slot, surface]);

  return <div ref={slot}>
    <dialog ref={dialog} className="hl-preview-dialog" aria-label={enterLabel}>
      <div ref={surface} tabIndex={-1} className="hl-preview-surface"
        data-preview-fullscreen-available={available ? "" : undefined}
        onClick={event => { if (isPreviewFullscreen(event.currentTarget)) event.stopPropagation(); }}
        onKeyDown={event => { if (isPreviewFullscreen(event.currentTarget)) event.stopPropagation(); }}
        onContextMenu={event => { if (isPreviewFullscreen(event.currentTarget)) event.stopPropagation(); }}>
        <div className="hl-preview-fullscreen-exit"><FullscreenButton label={exitLabel} exit onClick={() => close()} /></div>
        <PreviewFullscreenContext.Provider value={isFullscreen}>{children}</PreviewFullscreenContext.Provider>
      </div>
    </dialog>
  </div>;
}

export function isPreviewFullscreen(target: Element) {
  return Boolean(target.closest(".hl-preview-surface:is(:fullscreen, [data-preview-maximized])"));
}
