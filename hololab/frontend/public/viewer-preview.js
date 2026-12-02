const type = "hololab-viewer-context";
const topic = "hololab:preview/fullscreen";

const subscribers = new Set();
let disconnect;
let current;

/** Follow the fullscreen state of the owned same-origin canvas preview. */
export function subscribePreviewFullscreen(onChange) {
  return subscribePreviewState(({ isFullscreen }) => onChange({ isFullscreen }));
}

/** Follow both fullscreen and parallel state for the owning preview. */
export function subscribePreviewState(onChange) {
  const subscriber = { onChange };
  subscribers.add(subscriber);
  if (!disconnect) disconnect = connect();
  if (current !== undefined) onChange({ ...current });
  return () => {
    subscribers.delete(subscriber);
    if (!subscribers.size) disconnect?.();
  };
}

function connect() {
  const token = Array.from(crypto.getRandomValues(new Uint32Array(4))).join("-");
  const hosts = new Set();
  let host;
  const send = (target, op) => target.postMessage({ type, topic, version: 1, op, token }, location.origin);
  const receive = event => {
    const data = event.data;
    if (event.origin !== location.origin || !hosts.has(event.source) || (host && event.source !== host)
      || data?.type !== type || data.topic !== topic || data.version !== 1 || data.op !== "state"
      || data.token !== token || typeof data.payload?.isFullscreen !== "boolean") return;
    host = event.source;
    const { isFullscreen } = data.payload;
    const isParallelPreview = isFullscreen && data.payload.isParallelPreview === true;
    if (current?.isFullscreen === isFullscreen && current.isParallelPreview === isParallelPreview) return;
    current = { isFullscreen, isParallelPreview };
    for (const subscriber of subscribers) subscriber.onChange({ ...current });
  };
  window.addEventListener("message", receive);
  let parent = window;
  while (parent !== parent.parent) {
    parent = parent.parent;
    try {
      if (parent.location.origin !== location.origin) break;
    } catch { break; }
    hosts.add(parent);
    send(parent, "subscribe");
  }
  const close = () => {
    window.removeEventListener("pagehide", close);
    window.removeEventListener("message", receive);
    for (const target of hosts) send(target, "unsubscribe");
    disconnect = undefined;
    current = undefined;
  };
  window.addEventListener("pagehide", close, { once: true });
  return close;
}
