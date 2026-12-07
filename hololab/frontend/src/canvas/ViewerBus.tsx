import { createContext, useContext, useEffect, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import {
  BUS, MAX_TOPICS, TIMELINE_TOPIC, busMessage, decodePayload, newSession, validProgress, validTopic,
} from "../../vendor/ColmapUtil/src/viewerBusProtocol.js";

type Bucket = { remaining: number; updated: number };
const bucket = (capacity: number): Bucket => ({ remaining: capacity, updated: performance.now() });
function spend(limit: Bucket, cost: number, capacity: number, perSecond: number) {
  const now = performance.now();
  limit.remaining = Math.min(capacity, limit.remaining + (now - limit.updated) * perSecond / 1000);
  limit.updated = now;
  if (limit.remaining < cost) return false;
  limit.remaining -= cost;
  return true;
}

type Viewer = {
  document: Document;
  session: string;
  subscriptions: Set<string>;
  legacyReady: boolean;
  modernTimeline: boolean;
  input: Bucket;
};
function createBus() {
  const viewers = new Map<Window, Viewer>();
  const topics = new Map<string, Set<Window>>();
  const output = bucket(2048);

  function subscription(source: Window, viewer: Viewer, topic: string, enabled: boolean) {
    if (enabled) {
      if (viewer.subscriptions.size >= MAX_TOPICS || viewer.subscriptions.has(topic)) return;
      if (!topics.has(topic)) topics.set(topic, new Set());
      topics.get(topic)!.add(source);
      viewer.subscriptions.add(topic);
    } else {
      viewer.subscriptions.delete(topic);
      const listeners = topics.get(topic);
      listeners?.delete(source);
      if (!listeners?.size) topics.delete(topic);
    }
  }
  function remove(source: Window) {
    const viewer = viewers.get(source);
    if (!viewer) return;
    for (const topic of viewer.subscriptions) subscription(source, viewer, topic, false);
    viewers.delete(source);
  }
  function send(target: Window, data: Record<string, unknown>) {
    target.postMessage(data, location.origin);
  }
  function initialize(target: Window, session: string) {
    send(target, busMessage("init", { session }));
    send(target, { type: "hololab-timeline-init", version: 1, session });
  }
  function register(target: Window, document: Document) {
    remove(target);
    const session = newSession();
    viewers.set(target, { document, session, subscriptions: new Set(), legacyReady: false, modernTimeline: false, input: bucket(256) });
    initialize(target, session);
  }
  function current(target: Window, viewer: Viewer) {
    try { if (target.document === viewer.document) return true; } catch { /* Navigated across origins. */ }
    remove(target);
    return false;
  }
  function deliver(source: Window, topic: string, json: string, value: unknown) {
    const listeners = topics.get(topic);
    if (!listeners?.size) return;
    const count = listeners.size - Number(listeners.has(source));
    if (!count || !spend(output, count * (1 + json.length / 1024), 2048, 2048)) return;
    for (const target of listeners) {
      if (target === source) continue;
      const recipient = viewers.get(target)!;
      if (!current(target, recipient)) continue;
      const { session } = recipient;
      send(target, topic === TIMELINE_TOPIC && !recipient.modernTimeline
        ? { type: "hololab-timeline-seek", version: 1, session, progress: value }
        : busMessage("event", { session, topic, json }));
    }
  }
  function receive(event: MessageEvent) {
    const source = event.source as Window | null;
    const data = event.data;
    if (event.origin !== location.origin || !source || data?.version !== 1) return;
    const viewer = viewers.get(source);
    if (!viewer || !current(source, viewer)) return;
    const modern = data.type === BUS;
    const legacy = typeof data.type === "string" && data.type.startsWith("hololab-timeline-");
    if ((!modern && !legacy) || !spend(viewer.input, 1, 256, 180)) return;
    if ((modern && data.op === "probe") || data.type === "hololab-timeline-probe") {
      // Re-send only the requested protocol. Avoid resetting SDK subscriptions.
      send(source, modern ? busMessage("init", { session: viewer.session })
        : { type: "hololab-timeline-init", version: 1, session: viewer.session });
      return;
    }
    if (data.session !== viewer.session) return;
    if (modern) {
      const topic = data.topic;
      if (!validTopic(topic)) return;
      if (data.op === "subscribe" || data.op === "unsubscribe") {
        if (topic === TIMELINE_TOPIC && data.op === "subscribe") {
          viewer.modernTimeline = true;
          viewer.legacyReady = false;
        }
        subscription(source, viewer, topic, data.op === "subscribe");
      } else if (data.op === "publish" && typeof data.json === "string" &&
          spend(viewer.input, data.json.length / 1024, 256, 180)) {
        const payload = decodePayload(data.json);
        if (payload && (topic !== TIMELINE_TOPIC || validProgress(payload.value))) {
          deliver(source, topic, data.json, payload.value);
        }
      }
      return;
    }
    if (viewer.modernTimeline) return;
    if (data.type === "hololab-timeline-ready" || data.type === "hololab-timeline-unready") {
      viewer.legacyReady = data.type === "hololab-timeline-ready";
      subscription(source, viewer, TIMELINE_TOPIC, viewer.legacyReady);
    } else if (data.type === "hololab-timeline-scrub" && viewer.legacyReady && validProgress(data.progress)) {
      deliver(source, TIMELINE_TOPIC, JSON.stringify(data.progress), data.progress);
    }
  }
  return { register, remove, receive };
}

const ViewerBusContext = createContext<ReturnType<typeof createBus> | null>(null);

export function ViewerBusScope({ children }: { children: ReactNode }) {
  const [bus] = useState(createBus);
  useEffect(() => {
    window.addEventListener("message", bus.receive);
    return () => window.removeEventListener("message", bus.receive);
  }, [bus]);
  return <ViewerBusContext.Provider value={bus}>{children}</ViewerBusContext.Provider>;
}

export function useViewerBusFrame(ref: RefObject<HTMLIFrameElement>, revision?: string | number | null) {
  const bus = useContext(ViewerBusContext);
  const registered = useRef<Window | null>(null);
  function disconnect() {
    if (registered.current) bus?.remove(registered.current);
    registered.current = null;
  }
  useLayoutEffect(() => disconnect, [bus, ref, revision]);
  return () => {
    disconnect();
    const target = ref.current?.contentWindow;
    const document = ref.current?.contentDocument;
    if (target && document && bus) {
      registered.current = target;
      bus.register(target, document);
    }
  };
}
