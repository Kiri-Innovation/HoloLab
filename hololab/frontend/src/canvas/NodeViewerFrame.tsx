import { useStore } from "@xyflow/react";
import { packAssetUrl } from "../packageIdentity";
import { useEffect, useRef, useState } from "react";
import type { NodeViewerSpec } from "../wire";
import type { WorkflowViewerView } from "../api";
import { getHandleSummary, tailJobLog } from "../api";
import { WORKFLOW_FACTORY_VIEW } from "./workflowFactoryView";
import { versionedViewerUrl } from "./viewerBuild";
import { useViewerInteraction, ViewerInteractionShield, viewerInteractionStyle, VIEWER_INTERACTION_BORDER_PX } from "./ViewerInteraction";
import { useViewerBusFrame } from "./ViewerBus";
import { useCanvasContext } from "./CanvasContext";

export interface LiveViewerFrame {
  proxy_url: string;
  iteration: number | null;
  node_id: string | null;
}

// A pack viewer may request its natural content height via postMessage. Keep
// enough room for a useful diagnostic/dashboard while preventing a malformed
// or overly ambitious pack asset from making a canvas node unbounded.
const DEFAULT_VIEWER_HEIGHT = 336;
const MIN_VIEWER_HEIGHT = 160;
const MAX_VIEWER_HEIGHT = 520;

/** Convert an inner content height reported via ``hololab-viewer-resize`` into
 * an iframe border-box height by accounting for the top + bottom 1px borders.
 * Prevents exact-fit short viewers from overflowing by 2px when unlocked. */
export function clampViewerFrameHeight(requested: number): number {
  return Math.min(
    MAX_VIEWER_HEIGHT,
    Math.max(MIN_VIEWER_HEIGHT, Math.ceil(requested) + 2 * VIEWER_INTERACTION_BORDER_PX),
  );
}
// Capture before workflow navigation canonicalizes the URL and drops its query.
const DEBUG_VIEWERS = typeof window !== "undefined" && new URLSearchParams(window.location.search).get("debug") === "1";

/** A pack-owned iframe. It is a style/isolation boundary, not a sandbox for
 * mutually-hostile code: packs execute on the trusted developer node. */
export function NodeViewerFrame({
  viewer,
  packName,
  packVersion,
  assignedNodeId,
  frames,
  historyTarget,
  running,
  progress,
  jobId,
  workflowView,
  workflowViewLoaded,
  workflowViewManaged,
  onWorkflowDefaultChange,
  sceneUrl,
  assetUrl,
  refreshToken = 0,
  suppressAutoplay = false,
}: {
  viewer: NodeViewerSpec;
  packName: string;
  packVersion: string;
  assignedNodeId: string | null;
  frames: LiveViewerFrame[];
  historyTarget?: { handle_id: string; proxy_url: string; node_id: string } | null;
  jobId?: string | null;
  running: boolean;
  progress?: { current: number; total: number } | null;
  workflowView?: WorkflowViewerView | null;
  workflowViewLoaded: boolean;
  workflowViewManaged: boolean;
  onWorkflowDefaultChange?: (view: WorkflowViewerView | null) => void;
  /** Built-in Gaussian viewer uses the same focus/camera host without a pack relay. */
  sceneUrl?: string;
  /** Type-owned viewer assets use the same message protocol and host. */
  assetUrl?: string;
  suppressAutoplay?: boolean;
  /** Explicit node-local refresh; does not restart the live-glob poller. */
  refreshToken?: number;
}) {
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const { trackpadNavigation } = useCanvasContext();
  const [loaded, setLoaded] = useState(false);
  const [sceneReady, setSceneReady] = useState(false);
  const [assetError, setAssetError] = useState<string | null>(null);
  const [logProgress, setLogProgress] = useState<{ jobId: string; current: number; total: number } | null>(null);
  // Existing published packs may emit ITER records without a usable progress
  // regex. Recover from persisted logs, including after a browser reload.
  // Native job progress always takes precedence; never guess from frame count.
  useEffect(() => {
    if (!running || !jobId || progress) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const tail = await tailJobLog(jobId, { tail: 200, stream: "stdout" });
        for (const { line } of tail.lines.slice().reverse()) {
          const match = /\[ITER\s+(\d+)\/(\d+)\]/.exec(line);
          if (!match) continue;
          const current = Number(match[1]), total = Number(match[2]);
          if (total > 0 && current <= total && !cancelled) {
            setLogProgress({ jobId, current, total });
            break;
          }
        }
      } catch {
        // Startup/disconnect is transient. Keep the last known progress.
      } finally {
        if (!cancelled) timer = setTimeout(() => { void poll(); }, 1000);
      }
    };
    void poll();
    return () => { cancelled = true; clearTimeout(timer); };
  }, [jobId, running, progress]);
  const viewerProgress = progress ?? (logProgress?.jobId === jobId ? logProgress : null);
  const [liveFrames, setLiveFrames] = useState<LiveViewerFrame[]>([]);
  const refreshLiveFramesRef = useRef<(() => void) | null>(null);
  const [historyFrames, setHistoryFrames] = useState<LiveViewerFrame[]>([]);
  const [viewerHeight, setViewerHeight] = useState(DEFAULT_VIEWER_HEIGHT);
  // SplaTV is a square viewport; diagnostic viewers retain content sizing.
  const squareViewport = !!sceneUrl || (packName === "stg-to-splatv" && viewer.id === "splatv_scene");
  const { wrapperRef, activated, activate, onFrameLoad } = useViewerInteraction(true, squareViewport ? undefined : iframeRef);
  const [dualFocusReady, setDualFocusReady] = useState(false);
  const [focusDomain, setFocusDomain] = useState<string | null>(null);
  const activateRef = useRef(activate);
  activateRef.current = activate;
  useEffect(() => {
    if (!squareViewport || !dualFocusReady || activated) return;
    setFocusDomain(null);
    iframeRef.current?.contentWindow?.postMessage({ type: 'hololab-viewer-focus-host', active: false }, location.origin);
  }, [squareViewport, dualFocusReady, activated]);
  // CSS transforms do not resize iframe clientWidth. Send React Flow zoom
  // separately, replaying it after iframe/inner-viewer startup.
  const zoom = useStore((state) => state.transform[2]);
  const zoomRef = useRef(zoom);
  zoomRef.current = zoom;
  useEffect(() => {
    if (!squareViewport || !loaded) return;
    const timer = setTimeout(() => {
      iframeRef.current?.contentWindow?.postMessage({ type: 'set-render-scale', scale: zoom }, location.origin);
    }, 200);
    return () => clearTimeout(timer);
  }, [zoom, squareViewport, loaded, sceneReady, dualFocusReady]);

  const sentWorkflowDefaultRef = useRef(false);
  const nodeId = (frames.length ? frames[frames.length - 1].node_id : null)
    ?? historyTarget?.node_id
    ?? assignedNodeId;
  const src = assetUrl ?? (sceneUrl ? versionedViewerUrl(sceneUrl + (DEBUG_VIEWERS ? '&debug=1' : '')) : nodeId
    ? versionedViewerUrl(packAssetUrl(nodeId, packName, packVersion, viewer.entry) + (DEBUG_VIEWERS ? "?debug=1" : ""))
    : null);

  useEffect(() => {
    if (!src) return;
    const controller = new AbortController();
    setLoaded(false);
    setAssetError(null);
    void fetch(src, { signal: controller.signal, cache: "no-store" })
      .then((response) => {
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
      })
      .catch((error) => {
        if (error instanceof DOMException && error.name === "AbortError") return;
        setAssetError(`viewer 资源不可用（${String(error instanceof Error ? error.message : error)}）`);
      });
    return () => controller.abort();
  }, [src]);
  const connectViewerBus = useViewerBusFrame(iframeRef, assetError ? null : src);

  useEffect(() => {
    setViewerHeight(DEFAULT_VIEWER_HEIGHT);
    setDualFocusReady(false);
    setSceneReady(false);
    setFocusDomain(null);
    sentWorkflowDefaultRef.current = false;
  }, [src]);

  useEffect(() => {
    if (!workflowViewLoaded) sentWorkflowDefaultRef.current = false;
  }, [workflowViewLoaded]);

  useEffect(() => {
    function onMessage(event: MessageEvent) {
      const iframe = iframeRef.current;
      if (
        !iframe
        || event.origin !== window.location.origin
        || event.source !== iframe.contentWindow
      ) return;
      if (squareViewport && ['hololab-viewer-ready', 'hololab-viewer-focus-ready'].includes(event.data?.type)) {
        iframe.contentWindow?.postMessage({ type: 'set-render-scale', scale: zoomRef.current }, location.origin);
      }
      if (sceneUrl && event.data?.type === 'hololab-viewer-ready') {
        setSceneReady(true);
        return;
      }
      if (squareViewport && event.data?.viewer_id === viewer.id && event.data?.type === 'hololab-viewer-focus-ready') {
        setDualFocusReady(true);
        iframe.contentWindow?.postMessage({ type: 'hololab-viewer-focus-host', active: false, accent: getComputedStyle(wrapperRef.current!).getPropertyValue('--accent').trim() }, location.origin);
        return;
      }
      if (squareViewport && event.data?.viewer_id === viewer.id && event.data?.type === 'hololab-viewer-focus') {
        const domain = ['canvas', 'timeline'].includes(event.data.focus) ? event.data.focus : null;
        setFocusDomain(domain);
        if (domain) activateRef.current();
        else if (document.activeElement === iframe) wrapperRef.current?.focus({ preventScroll: true });
        return;
      }
      if (event.data?.type === "hololab-viewer-camera-default") {
        onWorkflowDefaultChange?.(event.data.view && typeof event.data.view === "object" ? event.data.view : null);
        return;
      }
      if (event.data?.type !== "hololab-viewer-resize" || event.data?.viewer_id !== viewer.id) {
        return;
      }
      if (squareViewport) return;
      const requested = Number(event.data.height);
      if (!Number.isFinite(requested)) return;
      setViewerHeight(clampViewerFrameHeight(requested));
    }
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [viewer.id, onWorkflowDefaultChange, squareViewport, sceneUrl]);

  useEffect(() => {
    if (!historyTarget) {
      setHistoryFrames([]);
      return;
    }
    setHistoryFrames([]);
    let cancelled = false;
    const base = historyTarget.proxy_url.replace(/\/$/, "");
    // Nodes predating the ``history_index`` schema field ignore it until
    // their next restart. ``state/previews/index.json`` is the STG private
    // diagnostics convention, retained as a backwards-compatible fallback.
    const historyIndex = viewer.history_index
      ?? (viewer.history_output === "state" ? "previews/index.json" : null);
    const restore = historyIndex
      ? fetch(`${base}/${historyIndex.split("/").map(encodeURIComponent).join("/")}`, {
        cache: "no-store",
      })
        .then(async (response) => {
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          const body = await response.json() as {
            frames?: Array<{ iteration?: unknown; path?: unknown }>;
          };
          return (body.frames ?? [])
            .filter((frame) => typeof frame.path === "string" && !frame.path.startsWith("/") && !frame.path.split("/").includes(".."))
            .map((frame) => ({
              // Frame paths are relative to the index file itself. This
              // keeps an index plus its private images movable as a unit
              // inside a semantic output directory (e.g. state/previews/).
              proxy_url: `${base}/${historyIndex.split("/").slice(0, -1).concat(String(frame.path).split("/")).map(encodeURIComponent).join("/")}`,
              iteration: typeof frame.iteration === "number" ? frame.iteration : null,
              node_id: null,
            }));
        })
      : getHandleSummary(historyTarget.handle_id)
        .then((summary) => (summary.fields.entries ?? [])
          .filter((entry) => !entry.is_dir && /\.png$/i.test(entry.name))
          .map((entry) => {
            const match = /iter[_]?(\d+)/.exec(entry.name);
            return {
              proxy_url: `${base}/${entry.name}`,
              iteration: match ? Number(match[1]) : null,
              node_id: null,
            };
          }));
    void restore
      .then((restored) => {
        if (cancelled) return;
        setHistoryFrames(restored);
      })
      .catch(() => {
        if (!cancelled) setHistoryFrames([]);
      });
    return () => { cancelled = true; };
  }, [historyTarget?.handle_id, historyTarget?.proxy_url, viewer.history_index, viewer.history_output, running, refreshToken]);

  useEffect(() => {
    setLiveFrames([]);
    if (!historyTarget || !running || !viewer.live_globs?.length) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    const url = new URL(historyTarget.proxy_url, window.location.origin);
    const parts = url.pathname.split("/").filter(Boolean);
    // /proxy/{node}/{workspace-relative output path}; the file server accepts
    // a base plus relative glob, not an absolute filesystem path.
    if (parts[0] !== "proxy" || parts.length < 3) return;
    const node = parts[1];
    const base = parts.slice(2).map(decodeURIComponent).join("/");
    const patterns = viewer.live_globs
      .map((glob) => viewer.history_output
        ? glob.replace(`{{ outputs.${viewer.history_output} }}/`, "")
        : "")
      .filter((glob) => glob && !glob.startsWith("/") && !glob.split("/").includes(".."));
    if (!patterns.length) return;
    const restore = async (scheduleNext = true) => {
      const settled = await Promise.allSettled(patterns.map(async (pattern) => {
        const query = new URLSearchParams({ base, pattern });
        const response = await fetch(`/proxy/${encodeURIComponent(node)}/_glob?${query}`, { cache: "no-store" });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const body = await response.json() as { files?: unknown[] };
        return (body.files ?? []).filter((file): file is string => typeof file === "string")
          .map((file) => ({
            proxy_url: `${historyTarget.proxy_url.replace(/\/$/, "")}/${file.split("/").map(encodeURIComponent).join("/")}`,
            iteration: (() => { const match = /iter[_]?(\d+)/.exec(file); return match ? Number(match[1]) : null; })(),
            node_id: historyTarget.node_id,
          }));
      }));
      if (!cancelled) {
        setLiveFrames((prior) => {
          const byUrl = new Map(prior.map((frame) => [frame.proxy_url, frame]));
          for (const result of settled) {
            if (result.status === "fulfilled") {
              for (const frame of result.value) byUrl.set(frame.proxy_url, frame);
            }
          }
          return [...byUrl.values()];
        });
        if (scheduleNext) timer = setTimeout(() => { void restore(); }, 1000);
      }
    };
    refreshLiveFramesRef.current = () => { void restore(false); };
    void restore();
    return () => {
      cancelled = true;
      clearTimeout(timer);
      refreshLiveFramesRef.current = null;
    };
  }, [historyTarget?.handle_id, historyTarget?.proxy_url, historyTarget?.node_id, running, viewer.history_output, viewer.live_globs]);

  useEffect(() => {
    if (refreshToken > 0) refreshLiveFramesRef.current?.();
  }, [refreshToken]);

  const allFrames = [...historyFrames, ...liveFrames, ...frames]
    .reduce<LiveViewerFrame[]>((out, frame) => {
      const index = out.findIndex((old) => frame.iteration != null
        ? old.iteration === frame.iteration
        : old.proxy_url === frame.proxy_url);
      if (index >= 0) out[index] = frame;
      else out.push(frame);
      return out;
    }, [])
    .sort((a, b) => (a.iteration ?? -1) - (b.iteration ?? -1));
  const allFramesRef = useRef(allFrames);
  allFramesRef.current = allFrames;
  const viewerStateKey = JSON.stringify([
    viewer.id,
    historyTarget?.proxy_url ?? null,
    running,
    viewerProgress?.current ?? null,
    viewerProgress?.total ?? null,
    allFrames.map((f) => [f.proxy_url, f.iteration, f.node_id]),
  ]);

  useEffect(() => {
    const target = iframeRef.current?.contentWindow;
    if (!target || !loaded) return;
    target.postMessage(
      {
        type: "hololab-viewer-state",
        viewer_id: viewer.id,
        frames: allFramesRef.current,
        // A node-owned viewer can consume its declared history output even
        // when it is a scalar file rather than a frame sequence.
        history_url: historyTarget?.proxy_url ?? null,
        running,
        progress: viewerProgress,
      },
      window.location.origin,
    );
  }, [loaded, viewerStateKey]);

  // A workflow default is an opening preference, not a live camera bus:
  // viewers already open must retain their own interactive orbit/zoom.
  useEffect(() => {
    const target = iframeRef.current?.contentWindow;
    if (!target || !loaded || (sceneUrl && !sceneReady) || !workflowViewLoaded || sentWorkflowDefaultRef.current) return;
    sentWorkflowDefaultRef.current = true;
    if (sceneUrl) {
      target.postMessage({ type: 'hololab-viewer-camera', managed: workflowViewManaged,
        view: workflowView ?? WORKFLOW_FACTORY_VIEW, factory_view: WORKFLOW_FACTORY_VIEW,
        has_default: workflowView != null }, window.location.origin);
      return;
    }
    target.postMessage({
      type: "hololab-viewer-state",
      viewer_id: viewer.id,
      frames: allFrames,
      history_url: historyTarget?.proxy_url ?? null,
      running,
      progress: viewerProgress,
      workflow_view: workflowView ?? null,
      workflow_factory_view: WORKFLOW_FACTORY_VIEW,
      workflow_view_managed: workflowViewManaged,
    }, window.location.origin);
  }, [loaded, sceneReady, sceneUrl, workflowViewLoaded, workflowViewManaged, workflowView, viewer.id]);

  if (!src) {
    return (
      <div style={{ padding: 12, color: "var(--inverse-muted)", fontSize: 11 }}>
        {running ? "等待训练节点分配…" : "尚未运行"}
      </div>
    );
  }
  if (assetError) {
    return <div data-preview-load-failed="" style={{ padding: 12, color: "var(--status-failed)", fontSize: 11 }}>{assetError}</div>;
  }
  return (
    <div ref={wrapperRef} tabIndex={-1} className={activated && trackpadNavigation ? "nowheel" : undefined} data-viewer-interaction={activated ? "active" : "inactive"} data-wheel-owner={activated ? "local" : undefined} style={{ position: "relative", outline: "none" }}>
    <iframe
      ref={iframeRef}
      src={src}
      title={viewer.title ?? viewer.id}
      sandbox="allow-scripts allow-same-origin"
      allow={suppressAutoplay ? "autoplay 'none'" : undefined}
      onLoad={() => { setLoaded(true); onFrameLoad(); connectViewerBus(); }}
      style={{ width: "100%", height: squareViewport ? "auto" : viewerHeight, aspectRatio: squareViewport ? "1 / 1" : undefined, boxSizing: "border-box", ...viewerInteractionStyle(activated && (!squareViewport || !dualFocusReady || focusDomain === 'canvas')), borderRadius: "var(--radius-sm)", display: "block", background: "#101216" }}
    />
    {(!activated || (squareViewport && dualFocusReady && !focusDomain)) && <ViewerInteractionShield forwardCanvasDrag={!squareViewport} activate={(event) => {
      activate();
      if (!dualFocusReady) return;
      const rect = event.currentTarget.getBoundingClientRect();
      iframeRef.current?.contentWindow?.postMessage({ type: 'hololab-viewer-focus-host', activate_at: {
        x: (event.clientX - rect.left) / rect.width,
        y: (event.clientY - rect.top) / rect.height,
      } }, location.origin);
    }} />}
    </div>
  );
}
