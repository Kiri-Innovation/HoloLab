import { isPreviewFullscreen } from "./PreviewFullscreen";
import { useEffect, useRef, useState, type CSSProperties, type ReactNode, type RefObject, type MouseEvent as ReactMouseEvent } from "react";

const SCROLL_GATE_ID = "hololab-host-scroll-gate";
/** Host-only stylesheet; removed verbatim on focus, without editing pack CSS. */
function lockFrameScroll(frame: HTMLIFrameElement | null, locked: boolean) {
  let doc: Document | null;
  try { doc = frame?.contentDocument ?? null; } catch { return; }
  if (!doc) return;
  doc.getElementById(SCROLL_GATE_ID)?.remove();
  if (!locked) return;
  const style = doc.createElement("style");
  style.id = SCROLL_GATE_ID;
  style.textContent = "html,body{overflow:hidden!important}*{scrollbar-width:none!important}*::-webkit-scrollbar{display:none!important}";
  (doc.head ?? doc.documentElement).append(style);
}

const ACTIVATED = "hololab-viewer-interaction-activated";

/** Host-side input gate shared by COLMAP and SplaTV. The first click only
 * unlocks the iframe; subsequent canvas clicks focus its camera controller.
 * Iframe wheel events do not bubble to the host, so intercept them BEFORE
 * they enter the iframe rather than changing the renderer's controls. */
export function useViewerInteraction(enabled = true, iframeRef?: RefObject<HTMLIFrameElement>) {
  const wrapperRef = useRef<HTMLDivElement>(null);
  const [activated, setActivated] = useState(false);
  const frameLoad = useRef<() => void>(() => {});
  useEffect(() => {
    if (!enabled) return;
    // Capture is required: xyflow/d3 stops bubbling mousedown events.
    const onDown = (event: MouseEvent) => {
      if (!wrapperRef.current?.contains(event.target as Node)) setActivated(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setActivated(false);
    };
    const onOther = (event: Event) => {
      if ((event as CustomEvent).detail !== wrapperRef.current) setActivated(false);
    };
    document.addEventListener("mousedown", onDown, true);
    document.addEventListener("keydown", onKey);
    window.addEventListener(ACTIVATED, onOther);
    return () => {
      document.removeEventListener("mousedown", onDown, true);
      document.removeEventListener("keydown", onKey);
      window.removeEventListener(ACTIVATED, onOther);
    };
  }, [enabled]);
  // Optional host gate for ordinary same-origin pack frames. Existing COLMAP /
  // SplaTV focus protocols keep their own keyboard handling unchanged.
  useEffect(() => {
    if (!enabled || !iframeRef) return;
    let inner: Document | null = null;
    const deactivate = () => {
      setActivated(false);
      if (document.activeElement === iframeRef.current) wrapperRef.current?.focus({preventScroll: true});
    };
    const key = (event: KeyboardEvent) => { if (event.key === "Escape") deactivate(); };
    const visibility = () => { if (document.hidden) deactivate(); };
    const attach = () => {
      inner?.removeEventListener("keydown", key, true);
      // Pack assets are same-origin; tolerate a viewer navigating elsewhere.
      try { inner = iframeRef.current?.contentDocument ?? null; } catch { inner = null; }
      inner?.addEventListener("keydown", key, true);
      setActivated(false);
      lockFrameScroll(iframeRef.current, true);
    };
    attach();
    frameLoad.current = attach;
    document.addEventListener("visibilitychange", visibility);
    return () => {
      inner?.removeEventListener("keydown", key, true);
      frameLoad.current = () => {};
      lockFrameScroll(iframeRef.current, false);
      document.removeEventListener("visibilitychange", visibility);
    };
  }, [enabled, iframeRef]);
  useEffect(() => {
    if (!enabled || !iframeRef) return;
    lockFrameScroll(iframeRef.current, !activated);
    return () => lockFrameScroll(iframeRef.current, false);
  }, [enabled, iframeRef, activated]);
  const activate = () => {
    window.dispatchEvent(new CustomEvent(ACTIVATED, { detail: wrapperRef.current }));
    setActivated(true);
  };
  return { wrapperRef, activated, activate, onFrameLoad: () => frameLoad.current() };
}

export const VIEWER_INTERACTION_BORDER_PX = 1;

/** Keep border width constant across inactive/active states so activation never
 * shrinks inner content boxes or triggers subpixel/1px overflow scrollbars. */
export function viewerInteractionBorder(activated: boolean) {
  return activated
    ? `${VIEWER_INTERACTION_BORDER_PX}px solid var(--accent)`
    : `${VIEWER_INTERACTION_BORDER_PX}px solid var(--border-strong)`;
}

/** Layout-invariant focus styling shared across iframe and native viewer gates. */
export function viewerInteractionStyle(activated: boolean): CSSProperties {
  return {
    border: viewerInteractionBorder(activated),
    outline: activated ? "1px solid var(--accent)" : "none",
    outlineOffset: activated ? "-1px" : undefined,
  };
}

export function ViewerInteractionShield({ activate, forwardCanvasDrag = false, topOffset = 0 }: {
  activate: (event: ReactMouseEvent<HTMLDivElement>) => void; forwardCanvasDrag?: boolean; topOffset?: number;
}) {
  const start = useRef<{x: number; y: number} | null>(null);
  return <div onPointerDown={event => { if (forwardCanvasDrag) event.stopPropagation(); }} onMouseDown={event => {
    start.current = null;
    if (!forwardCanvasDrag || event.button !== 0 || isPreviewFullscreen(event.currentTarget)) return;
    start.current = {x: event.clientX, y: event.clientY};
    const pane = event.currentTarget.closest(".react-flow")?.querySelector(".react-flow__pane");
    if (!pane) return;
    event.stopPropagation();
    // Let the existing canvas pan controller own the gesture, including its
    // movement threshold; do not invent another viewport/drag implementation.
    pane.dispatchEvent(new MouseEvent("mousedown", {bubbles: true, cancelable: true,
      view: window, button: event.button, buttons: event.buttons,
      clientX: event.clientX, clientY: event.clientY}));
  }} onClick={event => {
    if (forwardCanvasDrag && start.current && Math.hypot(event.clientX-start.current.x, event.clientY-start.current.y) > 3) return;
    activate(event);
  }} style={{
    position: "absolute", top: topOffset, right: 0, bottom: 0, left: 0, zIndex: 10,
    cursor: "default", background: "transparent",
  }} />;
}

/** Native diagnostic/text panels use the same ownership gate as iframe viewers. */
export function ViewerScrollRegion({children, maxHeight}: {children: ReactNode; maxHeight: number}) {
  const {wrapperRef, activated, activate} = useViewerInteraction();
  return <div ref={wrapperRef} tabIndex={-1} data-viewer-interaction={activated ? "active" : "inactive"}
    data-wheel-owner={activated ? "local" : undefined}
    className={activated ? "nodrag nopan nowheel" : "nodrag"}
    style={{position: "relative", ...viewerInteractionStyle(activated), borderRadius: "var(--radius-sm)"}}>
    <div style={{maxHeight, overflow: activated ? "auto" : "hidden"}}>{children}</div>
    {!activated && <ViewerInteractionShield activate={activate} forwardCanvasDrag />}
  </div>;
}
