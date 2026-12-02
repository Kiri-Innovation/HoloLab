import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import "./previewFullscreen.css";

const enterLabel = "全屏预览";
const exitLabel = "退出全屏";

export function usePreviewFullscreen() {
  const surface = useRef<HTMLDivElement>(null);
  const slot = useRef<HTMLDivElement>(null);
  const opener = useRef<HTMLButtonElement | null>(null);
  const [unavailable, setUnavailable] = useState(false);

  const enter = async (button: HTMLButtonElement) => {
    const element = surface.current;
    const layoutSlot = slot.current;
    if (!element || !layoutSlot || !element.hasAttribute("data-preview-fullscreen-available")
      || document.fullscreenElement || layoutSlot.style.height) return;
    // The top layer removes the surface from normal layout. Preserve the
    // node's dimensions so React Flow keeps the canvas and edges in place.
    layoutSlot.style.height = getComputedStyle(layoutSlot).height;
    opener.current = button;
    setUnavailable(false);
    try {
      if (document.fullscreenEnabled && element.requestFullscreen) {
        await element.requestFullscreen();
        if (!element.hasAttribute("data-preview-fullscreen-available") && document.fullscreenElement === element) {
          await document.exitFullscreen();
        }
        return;
      }
    } catch {
      // The browser or an embedding page can deny native fullscreen.
    }
    if (!element.isConnected || surface.current !== element
      || !element.hasAttribute("data-preview-fullscreen-available")) {
      layoutSlot.style.height = "";
      return;
    }
    try {
      // Use the top layer without moving the React subtree or reparenting
      // an iframe. A fixed descendant alone still inherits canvas zoom.
      element.setAttribute("popover", "manual");
      element.showPopover();
      element.classList.add("nowheel", "nopan", "nodrag");
      element.focus({ preventScroll: true });
    } catch {
      element.removeAttribute("popover");
      layoutSlot.style.height = "";
      setUnavailable(true);
    }
  };

  return { surface, slot, opener, enter, unavailable };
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
  const { surface, slot, opener } = fullscreen;
  const restoreFocus = useCallback(() => {
    opener.current?.focus({ preventScroll: true });
    opener.current = null;
  }, [opener]);
  const close = useCallback((element: HTMLElement | null = surface.current) => {
    if (!element) return;
    if (document.fullscreenElement === element) {
      void document.exitFullscreen().catch(() => {});
    }
    if (element.hasAttribute("popover")) {
      element.removeAttribute("popover");
      element.classList.remove("nowheel", "nopan", "nodrag");
    }
  }, [restoreFocus, surface]);

  useEffect(() => {
    const element = surface.current;
    const layoutSlot = slot.current;
    if (!element || !layoutSlot || !available) return;
    const holdFocus = (event: FocusEvent) => {
      if (!element.contains(event.target as Node)) element.focus({ preventScroll: true });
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
      element.classList.toggle("nowheel", active);
      element.classList.toggle("nopan", active);
      element.classList.toggle("nodrag", active);
      if (active) {
        document.addEventListener("focusin", holdFocus);
        element.querySelectorAll("iframe").forEach(attachFrame);
        element.focus({ preventScroll: true });
      } else {
        document.removeEventListener("focusin", holdFocus);
        detachFrames();
        layoutSlot.style.height = "";
        restoreFocus();
      }
    };
    // XYFlow intentionally allows middle-button pan even on nopan nodes.
    const onMiddleDown = (event: MouseEvent) => {
      if (active && event.button === 1) event.stopPropagation();
    };
    element.addEventListener("mousedown", onMiddleDown);
    element.addEventListener("toggle", sync);
    element.addEventListener("load", onLoad, true);
    element.addEventListener("keydown", onEscape);
    element.addEventListener("fullscreenchange", sync);
    return () => {
      document.removeEventListener("focusin", holdFocus);
      element.removeEventListener("mousedown", onMiddleDown);
      element.removeEventListener("toggle", sync);
      element.removeEventListener("load", onLoad, true);
      element.removeEventListener("keydown", onEscape);
      element.removeEventListener("fullscreenchange", sync);
      detachFrames();
      close(element);
      layoutSlot.style.height = "";
      element.classList.remove("nowheel", "nopan", "nodrag");
      if (active) restoreFocus();
    };
  }, [available, close, restoreFocus, slot, surface]);

  return <div ref={slot}>
    <div ref={surface} tabIndex={-1} className="hl-preview-surface"
      data-preview-fullscreen-available={available ? "" : undefined}
      onClick={event => { if (isPreviewFullscreen(event.currentTarget)) event.stopPropagation(); }}
      onKeyDown={event => { if (isPreviewFullscreen(event.currentTarget)) event.stopPropagation(); }}
      onContextMenu={event => { if (isPreviewFullscreen(event.currentTarget)) event.stopPropagation(); }}>
      <div className="hl-preview-fullscreen-exit"><FullscreenButton label={exitLabel} exit onClick={() => close()} /></div>
      {children}
    </div>
  </div>;
}

export function isPreviewFullscreen(target: Element) {
  return Boolean(target.closest(".hl-preview-surface:is(:fullscreen, [popover])"));
}
