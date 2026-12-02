const type = "hololab-viewer-context";
const topic = "hololab:preview/fullscreen";
type Subscription = { document: Document; token: string };
type State = { isFullscreen: boolean; isParallelPreview: boolean };
type Preview = { frames: Map<Window, Subscription>; readState: () => State };

const previews = new Map<Element, Preview>();

function owner(target: Window): Element | null {
  try {
    for (let child = target; child !== window && child !== child.parent; child = child.parent) {
      if (child.location.origin !== location.origin) return null;
      const surface = child.frameElement?.closest(".hl-preview-surface");
      if (surface && previews.has(surface)) return surface;
    }
  } catch { /* Cross-origin and opaque sandbox frames cannot opt in. */ }
  return null;
}

function send(target: Window, token: string, payload: State) {
  target.postMessage({ type, topic, version: 1, op: "state", token, payload }, location.origin);
}

function receive(event: MessageEvent) {
  const target = event.source as Window | null;
  const data = event.data;
  if (event.origin !== location.origin || !target || data?.type !== type || data.topic !== topic
    || data.version !== 1 || typeof data.token !== "string" || data.token.length > 64) return;
  const surface = owner(target);
  const preview = surface && previews.get(surface);
  if (!preview) return;
  if (data.op === "unsubscribe") {
    if (preview.frames.get(target)?.token === data.token) preview.frames.delete(target);
  } else if (data.op === "subscribe") {
    preview.frames.set(target, { document: target.document, token: data.token });
    send(target, data.token, preview.readState());
  }
}

/** State is private to this mounted surface, with a snapshot on subscribe. */
export function connectPreviewFullscreenFrames(surface: HTMLElement, readState: () => State) {
  const frames = new Map<Window, Subscription>();
  if (!previews.size) window.addEventListener("message", receive);
  previews.set(surface, { frames, readState });
  return {
    update(isFullscreen: boolean, isParallelPreview: boolean) {
      for (const [target, entry] of frames) {
        if (owner(target) !== surface || target.document !== entry.document) frames.delete(target);
        else send(target, entry.token, { isFullscreen, isParallelPreview });
      }
    },
    disconnect() {
      previews.delete(surface);
      frames.clear();
      if (!previews.size) window.removeEventListener("message", receive);
    },
  };
}
