import { useVideoProgress, videoSliderGesture } from "./VideoProgress";
import { formatVideoDuration } from "./videoDuration";
import { mediaVariant, PreviewQualityVideo, SourceLoading, SourceUnavailable } from "./PreviewMedia";
import { usePreviewIsFullscreen } from "./PreviewFullscreenContext";
import { binaryImageNames, fetchColmapModelFile, firstBinaryCameraDims, type ColmapFileStem } from "./colmapModelFiles";
import { colmap4dUrl } from './colmap4dUrls';
import { Colmap4DPreview } from "./Colmap4DPreview";
import { MediaResolution } from "./MediaResolution";
// In-canvas preview drawers.
//
// Each viewer takes a fully-resolved fetch URL (the gateway's
// ``/proxy/{node}/...`` sub-path, plus an optional ``member`` for
// dir-storage handles) and renders the underlying content inline.
//
// Design constraints (per the user's UX brief):
//   * Dark background with the content centred as the visual focus.
//   * Flat, no gradients, no glow.
//   * Sized to fit within the AlgorithmNode's expand slot without a modal.

import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useStore } from "@xyflow/react";
import { getHandleSummary } from "../api";
import { pLimitPriority, resilientFetch, useReconnectTick, useRetryTick } from "../net";
import { usePreviewLoadPriority } from "./previewLoadOrder";
import { RetryLink } from "../RetryLink";
import type {
  ComputeNode,
  HandleSummary,
  HandleSummaryEntry,
  OutputPreviewSpec,
} from "../wire";
import { useVideoBackground, VideoBackgroundButton } from "./VideoBackground";
import { LazyThumb } from "./LazyThumb";
import "./image-background.css";
import { OpenInCocoderButton } from "./OpenInCocoderButton";
import { LagsplatPreview } from "./LagsplatPreview";
import { useViewerBusFrame } from "./ViewerBus";
import { NodeViewerFrame } from "./NodeViewerFrame";
import { useCanvasContext } from "./CanvasContext";
import { WORKFLOW_FACTORY_VIEW } from "./workflowFactoryView";
import { versionedViewerUrl } from "./viewerBuild";
import { useViewerInteraction, ViewerInteractionShield, viewerInteractionStyle, ViewerScrollRegion } from "./ViewerInteraction";

// ---------------------------------------------------------------------------
// Common shell
// ---------------------------------------------------------------------------

const PREVIEW_SHELL: React.CSSProperties = {
  background: "var(--inverse-surface)",
  color: "var(--text-on-dark)",
  padding: "var(--space-2)",
  borderRadius: "var(--radius-md)",
  overflow: "hidden",
  fontFamily: "var(--font-sans)",
};

// Persisted drawers can auto-open, so their /proxy bytes must not contend with
// first-paint state/facts or thumbnail traffic.  The pool is intentionally
// local to full-size preview payloads.
const PROXY_IMAGE_RETRY_DELAYS_MS = [1_000, 2_000, 4_000];
const PROXY_RETRY_ICON = "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Cpath fill='%23b8c2d0' d='M25 8V3l-2 2a11 11 0 1 0 3 12h-3a8 8 0 1 1-2-6l-3 3h7V8Z'/%3E%3C/svg%3E";
const loadProxyPreview = pLimitPriority(2, (src: string) => new Promise<boolean>((resolve) => {
  const image = new Image();
  image.onload = () => resolve(true);
  image.onerror = () => resolve(false);
  image.src = src;
}));

function DeferredProxyImage(props: React.ImgHTMLAttributes<HTMLImageElement> & { src: string }) {
  const { src, onError, onClick, onKeyDown, title, ...rest } = props;
  const loadPriority = usePreviewLoadPriority();
  const [readySrc, setReadySrc] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  const [retryToken, setRetryToken] = useState(0);
  useEffect(() => {
    let active = true;
    setReadySrc(null);
    setFailed(false);
    const run = async () => {
      for (let attempt = 0; attempt <= PROXY_IMAGE_RETRY_DELAYS_MS.length; attempt += 1) {
        const candidate = attempt === 0 && retryToken === 0
          ? src
          : `${src}${src.includes("?") ? "&" : "?"}retry=${retryToken}-${attempt}`;
        if (await loadProxyPreview.withPriority(loadPriority, candidate)) {
          if (active) setReadySrc(candidate);
          return;
        }
        if (attempt < PROXY_IMAGE_RETRY_DELAYS_MS.length) {
          await new Promise(resolve => window.setTimeout(resolve, PROXY_IMAGE_RETRY_DELAYS_MS[attempt]));
        }
      }
      if (active) setFailed(true);
    };
    void run();
    return () => { active = false; };
  }, [src, retryToken]);
  const retry = () => setRetryToken(current => current + 1);
  return <img
    {...rest}
    src={readySrc ?? (failed ? PROXY_RETRY_ICON : undefined)}
    data-hl-proxy-image-state={failed ? "failed" : readySrc ? "loaded" : "loading"}
    data-hl-proxy-image-retry={failed ? "" : undefined}
    title={failed ? "预览加载失败，点击重试" : title}
    role={failed ? "button" : undefined}
    tabIndex={failed ? 0 : undefined}
    onClick={failed ? (event) => { event.stopPropagation(); retry(); } : onClick}
    onKeyDown={failed ? (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        event.stopPropagation();
        retry();
      }
    } : onKeyDown}
    onError={(event) => {
      // A cache eviction between the preflight and paint gets the same
      // bounded retry treatment; it no longer waits for a canvas remount.
      if (readySrc) retry();
      onError?.(event);
    }}
  />;
}

/** Loading / error / empty pill with the same visual weight for all viewers. */
function Status({ text, kind }: { text: string; kind: "loading" | "error" | "info" }) {
  const colour =
    kind === "error" ? "var(--error)" : kind === "loading" ? "var(--info)" : "var(--neutral)";
  return (
    <div
      style={{
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        minHeight: 60,
        color: colour,
        fontSize: 11,
      }}
    >
      {text}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Entry point — dispatch on the viewer name.
// ---------------------------------------------------------------------------

// Per-element data for partial-mode arrayed previews (fanout still in
// progress). Each entry is one done shard's own proxy URL — points at
// ``<parent_ws>/<port>/<element_id>/``, which is exactly the URL the
// scalar viewer expects for that element. ``expectedTotal`` is the
// parent's planned shard count, used for the pager's ``i / total`` text.
export interface PartialArrayedInfo {
  elements: { element_id: string; proxy_url: string; handle_id?: string }[];
  expectedTotal?: number;
}

export interface PreviewProps {
  // Backend-resolved type/pack preview. Tags never override this decision.
  spec?: OutputPreviewSpec;
  // Base URL of the handle. For file-storage handles this IS the file
  // URL. For dir-storage the viewer appends ``/`` + spec.member.
  baseUrl: string;
  storage: "dir" | "file";
  // Handle ID — needed by the video-grid viewer to fetch the directory
  // summary and by size-gated viewers that want ``size_bytes``. Optional
  // to keep the single-URL viewers callable without one.
  handleId?: string;
  // Producing node's local absolute path — the *dir* path when
  // ``storage === "dir"``. Only the video-grid's zoom overlay
  // currently uses it (to compose a per-entry absolute path for the
  // Cobrowser "Open in Cocoder" button). Other viewers ignore it.
  absolutePath?: string;
  // The compute node that produced the handle. Passed to the
  // Cobrowser "Open in Cocoder" button so it can look up
  // ``flops_executor_id`` at render time and know which node to
  // name in the "not configured" guide text.
  producingNode?: ComputeNode | null;
  // Retained for diagnostics when no renderer was resolved.
  tags?: string[];
  // Effective ``arrayed`` state of the port on this graph node
  // (manifest declaration OR pack.arrayable ∧ node.arrayed_toggle;
  // see ``effectivePortArrayed`` in ``tags.ts``). Preview routing
  // dispatches on ``arrayed<T>`` vs scalar ``T`` for tag families
  // that have a dedicated nested viewer (``arrayed<arrayed<image>>``
  // → ``NestedFrameSequencePreview``).
  arrayed?: boolean;
  // Per-dimension labels (outer→inner), when the port declares them.
  // Length = arrayed depth: ``["frame"]`` = 1-D, ``["frame","camera"]``
  // = 2-D. Undefined = legacy port that hasn't set ``dim_labels`` yet;
  // the paginator falls back to single-level. Only affects paginator
  // routing (recursive nesting for depth ≥ 2 with a generic scalar
  // viewer); tag-specific viewers like NestedFrameSequencePreview stay
  // in their own path.
  dimLabels?: string[];
  // Partial-preview payload — set by the drawer when the arrayed
  // parent's aggregate handle hasn't landed yet but at least one shard
  // has finished. ArrayedPaginator uses this instead of fetching the
  // aggregate summary. Ignored by scalar / non-arrayed viewers.
  partial?: PartialArrayedInfo;
  /** Remounting alone does not bypass browser image cache for file handles. */
  refreshToken?: number;
  matrix?: boolean;
}

function Colmap4DAutoDirPreview({
  baseUrl,
  handleId,
  partial,
  dimLabels,
  camsOnly,
  refreshToken,
  member,
}: {
  baseUrl: string;
  handleId?: string;
  partial?: PartialArrayedInfo;
  dimLabels?: string[];
  camsOnly: boolean;
  refreshToken: number;
  member: string;
}) {
  const [detectedArrayed, setDetectedArrayed] = useState(false);
  const [checkedArrayed, setCheckedArrayed] = useState(false);

  useEffect(() => {
    setDetectedArrayed(false);
    setCheckedArrayed(false);
  }, [baseUrl, handleId]);

  const renderScalar = useCallback(
    (url: string) => (
      <Colmap4DPreview
        key={url}
        camsOnly={camsOnly}
        refreshToken={refreshToken}
        baseUrl={colmap4dUrl(url, member)}
        imagesUrl={colmap4dUrl(url, "images")}
      />
    ),
    [camsOnly, refreshToken, member],
  );

  const handleMissingTables = useCallback(async (): Promise<boolean> => {
    if (!handleId || checkedArrayed) return false;
    setCheckedArrayed(true);
    try {
      const summary = await getHandleSummary(handleId);
      const entries = summary.fields?.entries ?? [];
      const hasChildDirs = entries.some((e) => e.is_dir && !e.name.startsWith("."));
      if (hasChildDirs) {
        setDetectedArrayed(true);
        return true;
      }
      return false;
    } catch {
      return false;
    }
  }, [handleId, checkedArrayed]);

  if (detectedArrayed) {
    return (
      <ArrayedPaginator
        baseUrl={baseUrl}
        handleId={handleId}
        partial={partial}
        dimLabels={dimLabels}
        renderScalar={renderScalar}
      />
    );
  }
  return (
    <Colmap4DPreview
      key={baseUrl}
      camsOnly={camsOnly}
      refreshToken={refreshToken}
      baseUrl={colmap4dUrl(baseUrl, member)}
      imagesUrl={colmap4dUrl(baseUrl, "images")}
      onMissingTables={handleId && !checkedArrayed ? handleMissingTables : undefined}
    />
  );
}

export function Preview({
  spec,
  baseUrl,
  storage,
  handleId,
  absolutePath,
  producingNode,
  tags,
  arrayed,
  dimLabels,
  partial,
  refreshToken = 0,
  matrix = false,
}: PreviewProps) {
  if (spec?.entry) {
    return <NodeViewerFrame
      viewer={{ id: "type-viewer", entry: spec.entry, renderer: "iframe" }}
      assetUrl={spec.entry}
      packName="" packVersion="" assignedNodeId={null}
      frames={[{ proxy_url: baseUrl, iteration: null, node_id: null }]}
      historyTarget={handleId ? { handle_id: handleId, proxy_url: baseUrl, node_id: "" } : null}
      running={false} workflowViewLoaded={true} workflowViewManaged={false}
      refreshToken={refreshToken} suppressAutoplay={matrix}
    />;
  }
  if (spec?.viewer === "colmap4d") {
    if (storage !== "dir") return <Status text="colmap4d preview requires a directory" kind="error" />;
    const camsOnly = Boolean(spec.options?.cams_only);
    const member = spec?.member ?? ".";
    const render = (url: string) => <Colmap4DPreview key={url}
      camsOnly={camsOnly} refreshToken={refreshToken}
      baseUrl={colmap4dUrl(url, member)}
      imagesUrl={colmap4dUrl(url, "images")} />;
    if (arrayed || partial) {
      return <ArrayedPaginator baseUrl={baseUrl} handleId={handleId} partial={partial} dimLabels={dimLabels} renderScalar={render} />;
    }
    return (
      <Colmap4DAutoDirPreview
        baseUrl={baseUrl}
        handleId={handleId}
        partial={partial}
        dimLabels={dimLabels}
        camsOnly={camsOnly}
        refreshToken={refreshToken}
        member={member}
      />
    );
  }
  if (spec?.viewer === "k4d" && storage === 'file') {
    return <K4dPreview url={baseUrl} refreshToken={refreshToken} />;
  }
  if (spec?.viewer === "splatv" && storage === 'file') {
    return <SplatvPreview url={baseUrl} refreshToken={refreshToken} />;
  }
  if (spec?.viewer === "ftgsply" && storage === 'file') {
    return <GaussianScenePreview url={baseUrl} ftgsPly refreshToken={refreshToken} />;
  }
  if (spec?.viewer === "ply-3dgs" && storage === 'file') {
    return <GaussianScenePreview url={baseUrl} refreshToken={refreshToken} />;
  }
  if (spec?.viewer === "open4dgs-plys" && storage === "dir") {
    return <Open4dgsPlysPreview baseUrl={baseUrl} handleId={handleId} refreshToken={refreshToken} />;
  }
  if (spec?.viewer === "image" && spec.options?.image_type && storage === "file") {
    return <ImagePreview url={baseUrl} refreshToken={refreshToken} />;
  }
  if (spec?.viewer === "image" && spec.options?.image_type && storage === "dir" && arrayed) {
    if (partial) {
      return <ArrayedPaginator
        baseUrl={baseUrl}
        partial={partial}
        dimLabels={dimLabels?.slice(0, 1)}
        renderScalar={(elementBaseUrl, elementHandleId) => <FrameStripPreview baseUrl={elementBaseUrl} handleId={elementHandleId} />}
      />;
    }
    return (dimLabels?.length ?? 1) > 1
      ? <NestedFrameSequencePreview baseUrl={baseUrl} handleId={handleId} />
      : <FrameStripPreview baseUrl={baseUrl} handleId={handleId} />;
  }
  if (
    spec?.viewer === "colmap-cams" &&
    storage === "dir"
  ) {
    return <ColmapCamsPreview baseUrl={baseUrl} refreshToken={refreshToken} />;
  }
  if (
    spec?.viewer === "colmap-points" &&
    storage === "dir"
  ) {
    if (arrayed) {
      return (
        <ArrayedPaginator
          baseUrl={baseUrl}
          handleId={handleId}
          partial={partial}
          dimLabels={dimLabels}
          prefetchElement={prefetchColmapPoints}
          renderScalar={(elementBaseUrl) => (
            <ColmapPointsPreview baseUrl={elementBaseUrl} refreshToken={refreshToken} />
          )}
        />
      );
    }
    return <ColmapPointsPreview baseUrl={baseUrl} refreshToken={refreshToken} />;
  }
  if (
    spec?.viewer === "colmap-frame" &&
    storage === "dir"
  ) {
    if (arrayed) {
      return (
        <ArrayedPaginator
          baseUrl={baseUrl}
          handleId={handleId}
          partial={partial}
          dimLabels={dimLabels}
          prefetchElement={prefetchColmapFrame}
          listMoreElements={listColmapFrames}
          renderScalar={(elementBaseUrl) => (
            <ColmapFramePreview baseUrl={elementBaseUrl} refreshToken={refreshToken} />
          )}
        />
      );
    }
    return <ColmapFramePreview baseUrl={baseUrl} refreshToken={refreshToken} />;
  }
  if (
    spec?.viewer === "rig-extrinsics" &&
    storage === "dir"
  ) {
    return <RigExtrinsicsPreview baseUrl={baseUrl} refreshToken={refreshToken} />;
  }
  if (
    spec?.viewer === "rig-points4d" &&
    storage === "dir"
  ) {
    return <RigPoints4dPreview baseUrl={baseUrl} refreshToken={refreshToken} />;
  }
  if (
    spec?.viewer === "rig-timeline" &&
    storage === "dir"
  ) {
    return <RigTimelinePreview baseUrl={baseUrl} />;
  }
  if (
    spec?.viewer === "nested-images" &&
    storage === "dir"
  ) {
    return <NestedFrameSequencePreview baseUrl={baseUrl} handleId={handleId} />;
  }
  if (
    spec?.viewer === "rig-capture" &&
    storage === "dir"
  ) {
    if (!handleId) {
      return (
        <div style={PREVIEW_SHELL}>
          <Status text="rig-capture preview needs a handle id" kind="error" />
        </div>
      );
    }
    return (
      <VideoGridPreview
        baseUrl={baseUrl}
        handleId={handleId}
        memberGlob={undefined}
        dirAbsolutePath={absolutePath}
        producingNode={producingNode}
        entryLabel={(name) => name.split("/", 1)[0] || null}
      />
    );
  }

  if (!spec || spec.viewer === "unregistered") {
    return (
      <div style={PREVIEW_SHELL}>
        <Status
          text={`no viewer registered for tags: ${(tags ?? []).join(", ") || "(none)"}`}
          kind="error"
        />
      </div>
    );
  }

  // Resolve the final URL once so each viewer has a plain string to work with.
  const url =
    storage === "dir" && spec.member && spec.viewer !== "video-grid"
      ? `${baseUrl.replace(/\/$/, "")}/${spec.member.replace(/^\//, "")}`
      : baseUrl;

  switch (spec.viewer) {
    case "k4d":
      return <K4dPreview url={url} refreshToken={refreshToken} />;
    case "ftgsply":
      return <GaussianScenePreview url={url} ftgsPly refreshToken={refreshToken} />;
    case "ply-3dgs":
      return <GaussianScenePreview url={url} refreshToken={refreshToken} />;
    case "open4dgs-plys":
      return <Open4dgsPlysPreview baseUrl={baseUrl} handleId={handleId} refreshToken={refreshToken} />;
    case "splatv":
      return <SplatvPreview url={url} refreshToken={refreshToken} />;
    case "lagsplat":
      return <LagsplatPreview baseUrl={baseUrl} />;
    case "video":
      return <VideoPreview url={url} matrix={matrix} />;
    case "image":
      return <ImagePreview url={url} refreshToken={refreshToken} />;
    case "text":
      return <TextPreview url={url} refreshToken={refreshToken} />;
    case "video-grid":
      if (!handleId) {
        return (
          <div style={PREVIEW_SHELL}>
            <Status text="video-grid needs a handle id (not provided)" kind="error" />
          </div>
        );
      }
      return (
        <VideoGridPreview
          baseUrl={baseUrl}
          handleId={handleId}
          memberGlob={spec.member}
          dirAbsolutePath={absolutePath}
          producingNode={producingNode}
        />
      );
    default: {
      // Compile-time exhaustiveness check: if someone widens
      // ``OutputPreviewSpec.viewer`` without adding a switch case here,
      // tsc rejects the assignment to ``never`` and the build fails.
      // Runtime still renders a labelled error (in case a *server*
      // rolls out a new viewer name before the frontend does).
      const unhandled = spec.viewer;
      return (
        <div style={PREVIEW_SHELL}>
          <Status text={`unknown viewer: ${unhandled as string}`} kind="error" />
        </div>
      );
    }
  }
}

// ---------------------------------------------------------------------------
// Basic-info panel — the fallback drawer body when the pack has no
// preview viewer for a port but a handle DOES exist. Shows the
// producer's on-disk path, storage kind, total size, and (for a
// dir) a compact listing so an operator can eyeball what the node
// produced without leaving the canvas. Same PREVIEW_SHELL chrome as
// the real viewers so switching drawer contents doesn't reflow.
//
// Rationale: the caret used to be gated on ``spec.preview`` being
// declared — pack authors who hadn't wired a viewer (stg-train,
// generic regrouping, colmap-assemble, …) had NO way to see their
// artifact from the canvas. Widening the caret to also open on a
// resolved handle means these nodes need *something* to show; this
// is that something.
// ---------------------------------------------------------------------------

// How many child rows the drawer lists before collapsing into a
// "+N more" tail. Tuned to fit the 340-px expanded slot without
// pushing the drawer taller than a real viewer.
const BASIC_INFO_MAX_ROWS = 8;

export interface BasicInfoPreviewProps {
  handleId: string;
  storage: "dir" | "file";
  absolutePath: string;
  // Falls back to the summary's own ``size_bytes`` when the caller
  // doesn't have one handy; passed in so a freshly-resolved handle
  // (HandleInfo.size_bytes) shows the number without waiting for the
  // summary round trip to complete.
  fallbackSize?: number | null;
}

export function BasicInfoPreview({
  handleId,
  storage,
  absolutePath,
  fallbackSize,
}: BasicInfoPreviewProps) {
  const [state, setState] = useState<
    | { kind: "loading" }
    | { kind: "ok"; summary: HandleSummary }
    | { kind: "err"; message: string }
  >({ kind: "loading" });
  const reconnectTick = useReconnectTick();
  const retry = useRetryTick();

  useEffect(() => {
    let cancelled = false;
    setState({ kind: "loading" });
    (async () => {
      try {
        const summary = await getHandleSummary(handleId);
        if (!cancelled) setState({ kind: "ok", summary });
      } catch (e) {
        if (!cancelled) setState({ kind: "err", message: (e as Error).message });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [handleId, reconnectTick, retry.tick]);

  const rows: Array<{ label: string; value: string; mono?: boolean }> = [];
  rows.push({ label: "path", value: absolutePath, mono: true });
  rows.push({ label: "storage", value: storage });

  if (state.kind === "ok") {
    const s = state.summary;
    const declaredSize = s.size_bytes ?? fallbackSize ?? null;
    if (storage === "file") {
      if (declaredSize !== null) {
        rows.push({ label: "size", value: humanBytes(declaredSize) });
      }
    } else {
      const entries = s.fields.entries ?? [];
      // Prefer the recursive-ish total the summary computed. For an
      // arrayed<T> handle that lives one level deeper, top-level
      // ``total_size_bytes`` is 0 — sum the enriched children so the
      // number isn't misleading.
      let totalBytes = (s.fields.total_size_bytes as number | undefined) ?? 0;
      if (!totalBytes) {
        for (const e of entries) {
          if (e.size_bytes) totalBytes += e.size_bytes;
          for (const c of e.children ?? []) {
            if (c.size_bytes) totalBytes += c.size_bytes;
          }
        }
      }
      if (totalBytes > 0 || declaredSize) {
        rows.push({
          label: "size",
          value: humanBytes(totalBytes || declaredSize),
        });
      }
      const entryCount = (s.fields.entry_count as number | undefined) ?? entries.length;
      rows.push({ label: "entries", value: String(entryCount) });
    }
  } else if (fallbackSize) {
    rows.push({ label: "size", value: humanBytes(fallbackSize) });
  }

  // For dir handles, list the top-level entries. When the layout is
  // arrayed (children present on dir entries) we show the leaf that
  // matters — the video / model / colmap file / … — plus its size so
  // the row is informative on its own.
  const listing = state.kind === "ok" ? summariseListing(state.summary) : null;

  return (
    <div
      data-hl-basic-info=""
      data-hl-storage={storage}
      style={{
        ...PREVIEW_SHELL,
        display: "flex",
        flexDirection: "column",
        gap: "var(--space-2)",
        minHeight: 96,
      }}
    >
      <div
        style={{
          display: "grid",
          gridTemplateColumns: "auto 1fr",
          gap: "4px 12px",
          fontSize: 11,
        }}
      >
        {rows.map((r) => (
          <Fragment key={r.label}>
            <div style={{ color: "var(--inverse-muted)", textAlign: "right" }}>
              {r.label}
            </div>
            <div
              title={r.mono ? r.value : undefined}
              style={{
                color: "var(--text-on-dark)",
                fontFamily: r.mono ? "var(--font-mono)" : "var(--font-sans)",
                wordBreak: r.mono ? "break-all" : "normal",
                userSelect: "text",
              }}
            >
              {r.value}
            </div>
          </Fragment>
        ))}
      </div>
      {state.kind === "loading" && (
        <div style={{ fontSize: 10, color: "var(--inverse-muted)" }}>
          loading…
        </div>
      )}
      {state.kind === "err" && (
        <div style={{ fontSize: 10, color: "var(--error)" }}>
          summary failed: {state.message}
          <RetryLink onRetry={retry.bump} />
        </div>
      )}
      {listing && listing.rows.length > 0 && (
        <div>
          <div
            style={{
              fontSize: 10,
              color: "var(--inverse-muted)",
              marginBottom: 4,
              fontFamily: "var(--font-mono)",
              letterSpacing: "0.02em",
              textTransform: "uppercase",
            }}
          >
            contents
          </div>
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "1fr auto",
              gap: "2px 12px",
              fontSize: 11,
              fontFamily: "var(--font-mono)",
              color: "var(--text-on-dark)",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {listing.rows.map((row) => (
              <Fragment key={row.name}>
                <span
                  title={row.name}
                  style={{
                    whiteSpace: "nowrap",
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    minWidth: 0,
                    color: row.isDir
                      ? "var(--inverse-muted)"
                      : "var(--text-on-dark)",
                  }}
                >
                  {row.name}
                  {row.isDir ? "/" : ""}
                </span>
                <span style={{ color: "var(--inverse-muted)", textAlign: "right" }}>
                  {row.sizeLabel}
                </span>
              </Fragment>
            ))}
            {listing.hiddenCount > 0 && (
              <>
                <span style={{ color: "var(--inverse-muted)" }}>
                  … +{listing.hiddenCount} more
                </span>
                <span />
              </>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

/** Collapse a directory summary into a compact list of leaf-oriented
 *  rows. For an arrayed layout (top-level all dirs with a single video-
 *  / model-shaped child) we surface the child's name + size — the dir
 *  wrapper adds no information at that level. For a plain flat layout
 *  we list the files directly. Rows are truncated to
 *  BASIC_INFO_MAX_ROWS.
 */
function summariseListing(summary: HandleSummary): {
  rows: Array<{ name: string; sizeLabel: string; isDir: boolean }>;
  hiddenCount: number;
} | null {
  if (summary.storage !== "dir") return null;
  const entries = summary.fields.entries ?? [];
  const rows: Array<{ name: string; sizeLabel: string; isDir: boolean }> = [];
  for (const e of entries) {
    if (e.name.startsWith(".")) continue;
    if (e.is_dir && e.children && e.children.length > 0) {
      // Arrayed-style: surface the (usually single) leaf inside.
      const leaves = e.children.filter((c) => !c.is_dir && !c.name.startsWith("."));
      if (leaves.length === 1) {
        rows.push({
          name: `${e.name}/${leaves[0].name}`,
          sizeLabel: humanBytes(leaves[0].size_bytes),
          isDir: false,
        });
        continue;
      }
      // Fallback for a dir with several files inside — show the dir
      // itself with a count so the row still fits one line.
      // If leaf count is 0 (all children are sub-dirs), show "dir"
      // rather than the misleading "0 files".
      rows.push({
        name: e.name,
        sizeLabel: leaves.length > 0 ? `${leaves.length} files` : "dir",
        isDir: true,
      });
      continue;
    }
    rows.push({
      name: e.name,
      sizeLabel: e.is_dir ? "dir" : humanBytes(e.size_bytes),
      isDir: e.is_dir,
    });
  }
  const shown = rows.slice(0, BASIC_INFO_MAX_ROWS);
  return { rows: shown, hiddenCount: Math.max(0, rows.length - shown.length) };
}

// ---------------------------------------------------------------------------
// Concrete viewers
// ---------------------------------------------------------------------------

function QualityImage({ source, src, thumbnail: Thumbnail = DeferredProxyImage, ...props }:
  React.ImgHTMLAttributes<HTMLImageElement> & {
    source: string; src: string;
    thumbnail?: typeof DeferredProxyImage;
  }) {
  const fullscreen = usePreviewIsFullscreen();
  const upgrade = fullscreen && source !== src;
  const [loaded, setLoaded] = useState<string>();
  const [failed, setFailed] = useState<string>();
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!upgrade) {
      setLoaded(undefined);
      setFailed(undefined);
    }
  }, [upgrade, source]);
  const showSource = upgrade && loaded === source && failed !== source;
  return <>
    <Thumbnail {...props} src={src}
      onLoad={event => { if (!showSource) props.onLoad?.(event); }}
      style={showSource ? { ...props.style, display: "none" } : props.style} />
    {upgrade && failed !== source && <img {...props} key={`${source}:${attempt}`} src={source} loading="lazy"
      aria-hidden={!showSource || undefined}
      style={showSource ? props.style : { ...props.style, position: "absolute", top: 0, width: 1, height: 1, opacity: 0 }}
      onLoad={event => {
        const image = event.currentTarget;
        props.onLoad?.(event);
        void image.decode().then(() => {
          if (!image.isConnected) return;
          setLoaded(source);
        }).catch(() => { if (image.isConnected) setFailed(source); });
      }}
      onError={() => setFailed(source)} />}
    {upgrade && !showSource && failed !== source && <SourceLoading kind="image" />}
    {upgrade && failed === source && <SourceUnavailable retry={Thumbnail === DeferredProxyImage ? () => {
      setAttempt(previous => previous + 1);
      setFailed(undefined);
    } : undefined} />}
  </>;
}

function VideoPreview({ url, matrix }: { url: string; matrix: boolean }) {
  const background = useVideoBackground();
  return (
    <div className="hl-video-preview hl-video-native" data-video-background={background} style={{ ...PREVIEW_SHELL, position: "relative" }}>
      <PreviewQualityVideo
        source={url}
        showResolution
        preview={mediaVariant(url, "_preview", "320x180", "fps=15&v=3-contain-even")}
        controls
        playsInline
        muted={matrix || undefined}
        preload={matrix ? "metadata" : undefined}
        style={{
          display: "block",
          width: "100%",
          maxHeight: 260,
          background: "var(--video-background)",
          borderRadius: "var(--radius-sm)",
        }}
      />

      <VideoBackgroundButton mode={background} />
    </div>
  );
}

function ImagePreview({ url, refreshToken = 0 }: { url: string; refreshToken?: number }) {
  const [reloadResult, setReloadResult] = useState<{ url: string } | { error: string }>();
  useEffect(() => {
    if (!refreshToken) return;
    const controller = new AbortController();
    let objectUrl: string | undefined;
    setReloadResult(undefined);
    void (async () => {
      try {
        const response = await fetch(mediaVariant(url, "_thumb", "480x320", "at=0&unpadded=true"), { cache: "reload", signal: controller.signal });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const blob = await response.blob();
        if (controller.signal.aborted) return;
        objectUrl = URL.createObjectURL(blob);
        setReloadResult({ url: objectUrl });
      } catch (error) {
        if (!controller.signal.aborted) setReloadResult({ error: String(error) });
      }
    })();
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [url, refreshToken]);

  const [size, setSize] = useState<{ src: string; width: number; height: number }>();
  if (refreshToken && !reloadResult) return <Status text="重新获取图像…" kind="loading" />;
  if (reloadResult && "error" in reloadResult) {
    return <Status text={`刷新图像失败：${reloadResult.error}`} kind="error" />;
  }
  return (
    <div style={{ ...PREVIEW_SHELL, position: "relative" }}>
      {/* Back only the image pixels; keep the surrounding shell unchanged. */}
      <QualityImage
        className="hl-image-background"
        key={url}
        source={url}
        src={reloadResult?.url ?? mediaVariant(url, "_thumb", "480x320", "at=0&unpadded=true")}
        onLoad={(event) => {
          const image = event.currentTarget;
          setSize({ src: url, width: image.naturalWidth, height: image.naturalHeight });
        }}
        onError={() => setSize(undefined)}
        alt="preview"
        style={{
          display: "block",
          margin: "0 auto",
          maxWidth: "100%",
          maxHeight: 260,
          borderRadius: "var(--radius-sm)",
        }}
      />
      {size?.src === url && <MediaResolution width={size.width} height={size.height} kind="image" />}
    </div>
  );
}

// Cap the fetched text so a huge log doesn't hang the browser.
const TEXT_MAX_BYTES = 64 * 1024;

function decodePreviewText(bytes: Uint8Array): string | null {
  // TextDecoder without ``fatal`` silently replaces arbitrary bytes with �,
  // which is exactly how a binary model becomes a convincing-looking blob of
  // junk in the drawer. NUL and other C0 controls are also invalid in our
  // plain-text preview contract (apart from normal whitespace).
  if (bytes.some((byte) => byte === 0 || (byte < 0x20 && byte !== 0x09 && byte !== 0x0a && byte !== 0x0d))) {
    return null;
  }
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    return null;
  }
}

function TextPreview({ url, refreshToken = 0 }: { url: string; refreshToken?: number }) {
  const [state, setState] = useState<
    | { kind: "loading" }
    | { kind: "ok"; body: string; truncated: boolean }
    | { kind: "binary" }
    | { kind: "err"; message: string }
  >({ kind: "loading" });
  const reconnectTick = useReconnectTick();
  const retry = useRetryTick();

  useEffect(() => {
    let cancelled = false;
    setState({ kind: "loading" });
    (async () => {
      try {
        // Range request to cap the download volume at TEXT_MAX_BYTES.
        const r = await resilientFetch(url, {
          cache: refreshToken ? "no-store" : undefined,
          headers: { Range: `bytes=0-${TEXT_MAX_BYTES - 1}` },
        });
        if (!r.ok && r.status !== 206) {
          throw new Error(`HTTP ${r.status}`);
        }
        const bytes = new Uint8Array(await r.arrayBuffer());
        if (cancelled) return;
        const body = decodePreviewText(bytes);
        if (body === null) {
          setState({ kind: "binary" });
          return;
        }
        setState({
          kind: "ok",
          body,
          truncated: bytes.byteLength >= TEXT_MAX_BYTES,
        });
      } catch (e) {
        if (cancelled) return;
        setState({ kind: "err", message: (e as Error).message });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [url, refreshToken, reconnectTick, retry.tick]);

  if (state.kind === "loading") return <div style={PREVIEW_SHELL}><Status text="loading…" kind="loading" /></div>;
  if (state.kind === "err")
    return (
      <div style={PREVIEW_SHELL}>
        <Status text={`load failed: ${state.message}`} kind="error" />
        <div style={{ textAlign: "center", marginTop: 4 }}>
          <RetryLink onRetry={retry.bump} />
        </div>
      </div>
    );
  if (state.kind === "binary") {
    return <div style={PREVIEW_SHELL}><Status text="no preview available for binary content" kind="info" /></div>;
  }
  return (
    <div style={PREVIEW_SHELL}>
      <ViewerScrollRegion maxHeight={260}><pre
        style={{
          margin: 0,
          fontSize: 11,
          lineHeight: 1.45,
          fontFamily:
            'ui-monospace, SFMono-Regular, Menlo, Monaco, "Cascadia Code", monospace',
          color: "var(--text-on-dark)",
          background: "transparent",

          whiteSpace: "pre-wrap",
          wordBreak: "break-word",
        }}
      >
        {state.body}
      </pre></ViewerScrollRegion>
      {state.truncated && (
        <div style={{ fontSize: "var(--fs-micro)", color: "var(--inverse-muted)", marginTop: "var(--space-1)" }}>
          truncated at {TEXT_MAX_BYTES / 1024} KiB · download the full file for the rest
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// SplatV: decode the header, show a metadata card.
//
// The file layout is: magic ``0x674B`` (2 bytes, little-endian) + 2 pad
// bytes + json_len (uint32 LE) + JSON header (variable) + texture bytes.
// The JSON header carries texture dimensions and (for our lite converter)
// a cameras array. A full WebGL 4D-splat renderer is future work — this
// info card proves the preview data-plane and gives at-a-glance
// confirmation that the artifact came out sane.
// ---------------------------------------------------------------------------

interface SplatvHeader {
  magicHex: string;
  jsonLen: number;
  totalSize: number;
  meta: unknown;
  gaussianCount: number | null;
  texWidth: number | null;
  texHeight: number | null;
  cameraCount: number | null;
}

async function fetchSplatvHeader(url: string, reload: boolean): Promise<SplatvHeader> {
  // Fetch just enough for the JSON header. 128 KiB is comfortably over the
  // ~74 KiB we've observed on real STG models; the fallback re-fetches
  // more if the header claims otherwise.
  const HEAD_PROBE = 128 * 1024;
  const r1 = await resilientFetch(url, { cache: reload ? "no-store" : undefined, headers: { Range: `bytes=0-${HEAD_PROBE - 1}` } });
  if (!r1.ok && r1.status !== 206) throw new Error(`HTTP ${r1.status}`);
  let buf = new Uint8Array(await r1.arrayBuffer());

  const dv0 = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
  const magic = dv0.getUint16(0, true);
  const jsonLen = dv0.getUint32(4, true);

  if (8 + jsonLen > buf.byteLength) {
    // The header is bigger than our probe — re-fetch the exact range.
    const r2 = await resilientFetch(url, { cache: reload ? "no-store" : undefined, headers: { Range: `bytes=0-${8 + jsonLen - 1}` } });
    if (!r2.ok && r2.status !== 206) throw new Error(`HTTP ${r2.status}`);
    buf = new Uint8Array(await r2.arrayBuffer());
  }

  const jsonBytes = buf.subarray(8, 8 + jsonLen);
  const jsonText = new TextDecoder("utf-8").decode(jsonBytes);
  let meta: unknown = null;
  try {
    meta = JSON.parse(jsonText);
  } catch {
    meta = jsonText.slice(0, 200);
  }

  // Total file size via a HEAD (some servers refuse — fall back to
  // ``content-range`` if the initial partial GET returned one).
  let totalSize = 0;
  const cr = r1.headers.get("content-range");
  if (cr) {
    const m = /\/(\d+)$/.exec(cr);
    if (m) totalSize = Number.parseInt(m[1], 10);
  }
  if (!totalSize) {
    const cl = r1.headers.get("content-length");
    if (cl) totalSize = Number.parseInt(cl, 10);
  }

  // Best-effort field extraction from the meta JSON.
  const firstEntry =
    Array.isArray(meta) && meta.length > 0 && typeof meta[0] === "object" && meta[0]
      ? (meta[0] as Record<string, unknown>)
      : null;
  const texWidth = firstEntry ? (firstEntry.texwidth as number | undefined) ?? null : null;
  const size = firstEntry ? (firstEntry.size as number | undefined) ?? null : null;
  // Each gaussian in the ``lite`` splatv format occupies 4 texels of
  // stride-4 RGBA8. Height = size / (texwidth * 4). Gaussians = size / 16.
  const texHeight = texWidth && size ? size / (texWidth * 4) : null;
  const gaussianCount = size ? Math.floor(size / 16) : null;
  const cameraCount =
    firstEntry && Array.isArray(firstEntry.cameras)
      ? (firstEntry.cameras as unknown[]).length
      : null;

  return {
    magicHex: `0x${magic.toString(16)}`,
    jsonLen,
    totalSize,
    meta,
    gaussianCount,
    texWidth,
    texHeight,
    cameraCount,
  };
}

function humanBytes(n: number | null | undefined): string {
  if (!n || n <= 0) return "?";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KiB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MiB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GiB`;
}

function Open4dgsPlysPreview({
  baseUrl,
  handleId,
  refreshToken = 0,
}: {
  baseUrl: string;
  handleId?: string;
  refreshToken?: number;
}) {
  const [state, setState] = useState<
    { kind: "loading" } | { kind: "ok"; frames: string[] } | { kind: "err"; message: string }
  >({ kind: "loading" });
  const [index, setIndex] = useState(0);
  const reconnectTick = useReconnectTick();
  const retry = useRetryTick();

  useEffect(() => {
    let cancelled = false;
    setState({ kind: "loading" });
    setIndex(0);
    (async () => {
      try {
        if (!handleId) throw new Error("open4dgs-plys preview needs a handle id");
        const summary = await getHandleSummary(handleId);
        const frames = (summary.fields.entries ?? [])
          .filter((entry) => !entry.is_dir && /^frame_\d{6}\.ply$/.test(entry.name))
          .map((entry) => entry.name)
          .sort();
        if (frames.length === 0) throw new Error("no frame_XXXXXX.ply files in this open4dgs-plys directory");
        if (!cancelled) setState({ kind: "ok", frames });
      } catch (e) {
        if (!cancelled) setState({ kind: "err", message: (e as Error).message });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [handleId, reconnectTick, retry.tick, refreshToken]);

  if (state.kind === "loading") {
    return (
      <div style={PREVIEW_SHELL}>
        <Status text="loading Open4DGS PLY frames" kind="loading" />
      </div>
    );
  }
  if (state.kind === "err") {
    return (
      <div style={PREVIEW_SHELL}>
        <Status text={state.message} kind="error" />
      </div>
    );
  }

  const safeIndex = Math.min(index, state.frames.length - 1);
  const frame = state.frames[safeIndex];
  const frameUrl = `${baseUrl.replace(/\/$/, "")}/${frame}`;
  return (
    <div style={{ display: "flex", flexDirection: "column", height: "100%", minHeight: 0, background: "#111" }}>
      <div style={{ display: "flex", alignItems: "center", gap: 8, padding: "6px 8px", color: "#ddd", fontSize: 11 }}>
        <button type="button" onClick={() => setIndex((value) => Math.max(0, value - 1))} disabled={safeIndex <= 0}>
          上一帧
        </button>
        <input
          type="range"
          min={0}
          max={state.frames.length - 1}
          value={safeIndex}
          onChange={(event) => setIndex(Number(event.target.value))}
          style={{ flex: 1 }}
        />
        <button
          type="button"
          onClick={() => setIndex((value) => Math.min(state.frames.length - 1, value + 1))}
          disabled={safeIndex >= state.frames.length - 1}
        >
          下一帧
        </button>
        <span>
          {frame} ({safeIndex + 1}/{state.frames.length})
        </span>
      </div>
      <div style={{ flex: 1, minHeight: 0 }}>
        <GaussianScenePreview url={frameUrl} refreshToken={refreshToken} />
      </div>
    </div>
  );
}

function GaussianScenePreview({ url, staticPly = true, ftgsPly = false, k4d = false, refreshToken = 0 }: { url: string; staticPly?: boolean; ftgsPly?: boolean; k4d?: boolean; refreshToken?: number }) {
  const { viewer_view, viewer_view_loaded, viewer_view_managed, setViewerDefault } = useCanvasContext();
  const embed = k4d ? 'k4d' : ftgsPly ? 'ftgsply' : 'splatv';
  const id = k4d ? 'k4d_scene' : ftgsPly ? 'ftgsply_scene' : 'splatv_scene';
  const title = k4d ? 'K4D 4D Gaussian viewer' : ftgsPly ? 'FreeTimeGS PLY 4D viewer' : staticPly ? '3D Gaussian PLY' : 'SplaTV 4D viewer';
  return <NodeViewerFrame key={url}
    viewer={{ id, title, renderer: 'iframe', entry: '', default: true }}
    packName="" packVersion="" assignedNodeId={null} frames={[]} running={false}
    sceneUrl={`/colmaputil/index.html?embed=${embed}${!k4d && !ftgsPly && staticPly ? '&format=ply-3dgs' : ''}&src=${encodeURIComponent(url)}${refreshToken ? `&reloadModel=${refreshToken}` : ''}`}
    workflowView={viewer_view} workflowViewLoaded={viewer_view_loaded}
    workflowViewManaged={viewer_view_managed} onWorkflowDefaultChange={setViewerDefault}
  />;
}

async function fetchK4dHeader(url: string, reload: boolean): Promise<{ gaussianCount: number | null; version: string }> {
  const HEAD_PROBE = 64 * 1024;
  const r1 = await resilientFetch(url, { cache: reload ? "no-store" : undefined, headers: { Range: `bytes=0-${HEAD_PROBE - 1}` } });
  if (!r1.ok && r1.status !== 206) throw new Error(`HTTP ${r1.status}`);
  let buf = new Uint8Array(await r1.arrayBuffer());
  if (buf.byteLength < 16) throw new Error("K4D header truncated (< 16 bytes)");
  const dv0 = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
  const magic = dv0.getUint32(0, true);
  if (magic !== 0x3144344b) throw new Error(`invalid K4D magic 0x${magic.toString(16)}`);
  const vMaj = dv0.getUint16(4, true);
  const vMin = dv0.getUint16(6, true);
  const flags = dv0.getUint32(8, true);
  const mlen = dv0.getUint32(12, true);
  if (vMaj !== 1) throw new Error(`unsupported K4D major version ${vMaj}`);
  if (flags !== 0) throw new Error(`unsupported K4D flags 0x${flags.toString(16)}`);
  if (mlen === 0 || mlen > 16 * 1024 * 1024) throw new Error(`invalid K4D manifest length ${mlen}`);
  if (16 + mlen > buf.byteLength) {
    const r2 = await resilientFetch(url, { cache: reload ? "no-store" : undefined, headers: { Range: `bytes=0-${16 + mlen - 1}` } });
    if (!r2.ok && r2.status !== 206) throw new Error(`HTTP ${r2.status}`);
    buf = new Uint8Array(await r2.arrayBuffer());
  }
  const meta = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(buf.subarray(16, 16 + mlen)));
  if (meta?.format !== "k4d" || meta?.schema_version !== 1) throw new Error("invalid K4D manifest");
  if (Array.isArray(meta.required_extensions) && meta.required_extensions.length > 0) {
    throw new Error(`unsupported K4D required_extensions: ${meta.required_extensions.join(", ")}`);
  }
  return {
    gaussianCount: typeof meta.gaussian_count === "number" ? meta.gaussian_count : null,
    version: `${vMaj}.${vMin}`,
  };
}

function K4dPreview({ url, refreshToken = 0 }: { url: string; refreshToken?: number }) {
  const [state, setState] = useState<
    | { kind: "loading" }
    | { kind: "ok" }
    | { kind: "err"; message: string }
  >({ kind: "loading" });
  const reconnectTick = useReconnectTick();
  const retry = useRetryTick();

  useEffect(() => {
    let cancelled = false;
    setState({ kind: "loading" });
    (async () => {
      try {
        await fetchK4dHeader(url, refreshToken > 0);
        if (!cancelled) setState({ kind: "ok" });
      } catch (e) {
        if (!cancelled) setState({ kind: "err", message: (e as Error).message });
      }
    })();
    return () => { cancelled = true; };
  }, [url, refreshToken, reconnectTick, retry.tick]);

  if (state.kind === "loading") return <div style={PREVIEW_SHELL}><Status text="decoding k4d header…" kind="loading" /></div>;
  if (state.kind === "err") {
    return (
      <div style={PREVIEW_SHELL}>
        <Status text={`load failed: ${state.message}`} kind="error" />
        <div style={{ textAlign: "center", marginTop: 4 }}>
          <RetryLink onRetry={retry.bump} />
        </div>
      </div>
    );
  }
  return (
    <div style={PREVIEW_SHELL}>
      <GaussianScenePreview url={url} staticPly={false} k4d refreshToken={refreshToken} />
    </div>
  );
}

function SplatvPreview({ url, refreshToken = 0 }: { url: string; refreshToken?: number }) {
  const [state, setState] = useState<
    | { kind: "loading" }
    | { kind: "ok"; header: SplatvHeader }
    | { kind: "err"; message: string }
  >({ kind: "loading" });
  const reconnectTick = useReconnectTick();
  const retry = useRetryTick();

  useEffect(() => {
    let cancelled = false;
    setState({ kind: "loading" });
    (async () => {
      try {
        const header = await fetchSplatvHeader(url, refreshToken > 0);
        if (!cancelled) setState({ kind: "ok", header });
      } catch (e) {
        if (!cancelled) setState({ kind: "err", message: (e as Error).message });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [url, refreshToken, reconnectTick, retry.tick]);

  if (state.kind === "loading") return <div style={PREVIEW_SHELL}><Status text="decoding splatv header…" kind="loading" /></div>;
  if (state.kind === "err")
    return (
      <div style={PREVIEW_SHELL}>
        <Status text={`load failed: ${state.message}`} kind="error" />
        <div style={{ textAlign: "center", marginTop: 4 }}>
          <RetryLink onRetry={retry.bump} />
        </div>
      </div>
    );

  return (
    <div style={PREVIEW_SHELL}>
      <GaussianScenePreview url={url} staticPly={false} refreshToken={refreshToken} />
    </div>
  );
}

// ---------------------------------------------------------------------------
// Video-grid: multi-camera preview with shared playback controls.
//
// The tiles are pure video frames — no filenames, no play chevrons, no
// metadata footer. That info lives in a hover tooltip so a dense 5×5
// grid stays quiet and readable at a glance. A single shared control
// bar below the grid drives all N videos in lockstep so a 21-camera
// dataset scrubs as one clip. Click a tile to zoom into it (large view
// with a ← back pill, Esc also exits); the shared bar keeps running
// so grid ↔ zoom transitions are continuous.
//
// Sync model
// ~~~~~~~~~~
//   * Each mounted video (grid tile + optional zoom overlay) registers
//     into a ``Map<id, HTMLVideoElement>`` ref bag. play / pause / seek
//     iterate the map so all cameras stay in step.
//   * Exactly one "master" reports ``timeupdate`` back into React state
//     (grid tile 0 normally; the zoom video while zoomed). That caps
//     bar-repaint rate at ~4 Hz instead of ~4×N Hz on a big array.
//   * Duration = ``max`` across all loaded metadata. Multi-cam
//     datasets usually have identical durations; when they don't,
//     individual tiles freeze on their last frame past their own end
//     while the shared bar keeps advancing through the longest clip.
//     That's less confusing than the bar stopping while most videos
//     still have footage.
//   * Muted always — 21 concurrent audio tracks would be chaos, and
//     muted playback also side-steps the autoplay-with-audio gate.
//
// Concurrency budget
// ~~~~~~~~~~~~~~~~~~
//   All N tile videos decode concurrently while playing. Muted HW-
//   decoded H.264 from a local endpoint sits comfortably inside a
//   modern browser's decoder pool — the cook_spinach dataset (21×
//   ~7 MiB clips) plays smoothly in tests. Zoom adds one more
//   concurrent decoder for the enlarged view. If a future dataset
//   stresses this budget we can pause grid tiles on zoom and drive the
//   grid off ``requestVideoFrameCallback`` snapshots; not warranted
//   yet.
// ---------------------------------------------------------------------------

// Frontend renders tiles at ~160x90 CSS px on a standard-DPI display; the
// backend generates thumbs at 2x for retina. ``pad`` in the ffmpeg filter
// letterboxes so the aspect stays clean regardless of source.
const THUMB_W = 320;
const THUMB_H = 180;
const THUMB_AT_SECONDS = 1.0;

// Low-res proxy video used for grid tiles. The full-res source (~2.7K
// / 30 fps on typical multi-cam datasets) is fine for the zoom view
// where only ONE decoder is active, but 21 concurrent HW-decoded 2.7K
// streams do not fit in any browser's decoder pool — we've seen the
// grid stall to a slideshow. The node's ``/_preview`` endpoint
// transcodes to H.264 baseline at these dims + fps, caches on disk,
// and streams the ~100 KiB output. Bigger than the still thumbnail
// but two orders of magnitude smaller than the source. Grid tiles use
// this URL; the zoom overlay keeps the full-res source (one decoder
// is fine).
const PREVIEW_W = 320;
const PREVIEW_H = 180;
const PREVIEW_FPS = 15;

const VIDEO_EXTS = [".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"];

function isVideoName(name: string): boolean {
  const n = name.toLowerCase();
  return VIDEO_EXTS.some((ext) => n.endsWith(ext));
}

/** Minimal ``*``/``?`` glob → RegExp. We deliberately keep this small
 *  (no character classes, no braces) — pack authors only ever want to
 *  narrow by extension, e.g. ``*.mp4``.
 */
function globToRegExp(glob: string): RegExp {
  const escaped = glob.replace(/[.+^${}()|[\]\\]/g, "\\$&");
  const withStar = escaped.replace(/\*/g, ".*").replace(/\?/g, ".");
  return new RegExp(`^${withStar}$`, "i");
}

function filterEntries(
  entries: HandleSummaryEntry[],
  glob: string | null | undefined,
): HandleSummaryEntry[] {
  // Flatten arrayed<video-source> layouts: ``builtin/video-array-source`` (and any
  // future arrayed producer) lays elements out as
  // ``<parent>/<element>/<video>``, so the top level is all dirs and the
  // video is one level down. The server enriches directory entries with an
  // immediate ``children`` list (see handle_summary._summarize_dir), so
  // when a top-level entry looks like an arrayed element (dir, no
  // dot-prefix, at least one video-shaped child) we emit one flattened
  // entry per contained video with ``name = "<element>/<video>"``. The
  // URL builders below split on ``/`` and encode each segment
  // independently so the slash survives into the request path.
  const visible: HandleSummaryEntry[] = [];
  for (const e of entries) {
    if (e.name.startsWith(".")) continue;
    if (!e.is_dir) {
      visible.push(e);
      continue;
    }
    if (!e.children) continue;
    for (const c of e.children) {
      if (c.is_dir || c.name.startsWith(".")) continue;
      visible.push({
        name: `${e.name}/${c.name}`,
        is_dir: false,
        size_bytes: c.size_bytes,
      });
    }
  }
  if (glob && glob.trim()) {
    const re = globToRegExp(glob.trim());
    // Match the glob against the leaf name so a manifest that says
    // ``*.mp4`` still works whether the entry is flat or nested.
    return visible.filter((e) => re.test(leafName(e.name)));
  }
  return visible.filter((e) => isVideoName(e.name));
}

function leafName(name: string): string {
  const i = name.lastIndexOf("/");
  return i < 0 ? name : name.slice(i + 1);
}

/** Encode each ``/``-separated segment independently so the slash stays a
 *  path separator in the constructed URL. ``encodeURIComponent`` on the
 *  whole path would turn ``cam00/cam00.mp4`` into ``cam00%2Fcam00.mp4``,
 *  which the node fileserver would reject as a missing file.
 */
function encodePathSegments(path: string): string {
  return path.split("/").map(encodeURIComponent).join("/");
}

interface VideoGridProps {
  baseUrl: string;
  handleId: string;
  memberGlob: string | null | undefined;
  // Cobrowser integration — the builtin/video-array-source dir's absolute
  // path on the producing node + the compute node itself. Used to
  // build a per-tile "Open in Cocoder" call inside the zoom overlay.
  // Undefined / null when caller didn't thread them through — the
  // zoom overlay simply hides the button in that case.
  dirAbsolutePath?: string;
  producingNode?: ComputeNode | null;
  // Optional per-tile label — the returned string is drawn as a small
  // bottom-left pill on top of the video thumbnail. Used by
  // rig-capture-source's preview to surface the alias (``cam0``) up
  // top instead of the raw ``<alias>/<orig-timestamp>.mp4`` string
  // that ends up in the tooltip. Default (undefined / null return) =
  // no label overlay, preserving the builtin/video-array-source look.
  entryLabel?: (name: string) => string | null;
}

// Gap between tiles (CSS px). Kept small so a dense 5×5 layout doesn't
// waste half its area on gutter.
const GRID_GAP = 6;

// Minimum height (CSS px) the grid area grows to when a tile is
// zoomed. Applied as ``minHeight`` so datasets with tall natural grids
// (many rows) keep their taller layout, while sparse arrays get a
// comfortable zoom canvas instead of a cramped strip.
const ZOOM_MIN_H = 220;

/** Layout math for the non-scrolling grid.
 *
 *  Given ``N`` entries and a container width ``W``, pick a column count
 *  that keeps tiles as large as possible while ensuring the resulting
 *  ``ceil(N/cols) × tile_h`` block fits inside the container's height
 *  budget (if one is provided).
 *
 *  Tile aspect is fixed at 16:9 to match the ffmpeg-generated thumbs.
 *  When ``W`` is unknown (first render, before ResizeObserver fires) we
 *  return a sensible default so React doesn't paint a zero-size grid.
 */
function computeGridLayout(
  n: number,
  containerW: number,
  containerH: number | null,
): { cols: number; rows: number; tileW: number; tileH: number } {
  const w = Math.max(80, containerW || 320);
  const safeN = Math.max(1, n);
  // Pick cols by an aspect-ratio heuristic: ``sqrt(N)`` gives a
  // roughly-square grid of 16:9 tiles, which lines up nicely with the
  // user's 21-camera → 5×5 example. When a container height budget is
  // supplied, we then walk cols upward if the natural layout would
  // overflow.
  let cols = Math.min(safeN, Math.max(1, Math.ceil(Math.sqrt(safeN))));
  const tileFor = (c: number) => {
    const tw = (w - GRID_GAP * (c - 1)) / c;
    const th = tw * (9 / 16);
    const r = Math.ceil(safeN / c);
    const totalH = r * th + GRID_GAP * (r - 1);
    return { tw, th, r, totalH };
  };
  if (containerH !== null) {
    while (cols < safeN && tileFor(cols).totalH > containerH) {
      cols += 1;
    }
  }
  const { tw, th, r } = tileFor(cols);
  return { cols, rows: r, tileW: tw, tileH: th };
}

/** Track an element's CSS-pixel width via ResizeObserver.
 *
 *  Height isn't tracked — the grid is content-sized, so the outer
 *  container's height is *determined by* the layout we compute, not
 *  the other way round. Callers that need a height budget pass one in
 *  explicitly (``computeGridLayout``'s third arg).
 */
function useElementWidth(): [(el: HTMLDivElement | null) => void, number] {
  const [w, setW] = useState<number>(0);
  const observerRef = useRef<ResizeObserver | null>(null);
  const setRef = (el: HTMLDivElement | null) => {
    if (observerRef.current) {
      observerRef.current.disconnect();
      observerRef.current = null;
    }
    if (!el) return;
    setW(el.clientWidth);
    const ro = new ResizeObserver((entries) => {
      for (const e of entries) {
        setW(Math.round(e.contentRect.width));
      }
    });
    ro.observe(el);
    observerRef.current = ro;
  };
  return [setRef, w];
}

// ID used to key the zoom overlay's video into the shared refs map.
const ZOOM_REF_ID = "__zoom__";

/** Format a seconds count as ``M:SS`` (or ``H:MM:SS`` past an hour). */
function formatTime(t: number): string {
  if (!Number.isFinite(t) || t < 0) t = 0;
  const total = Math.floor(t);
  const s = total % 60;
  const m = Math.floor(total / 60) % 60;
  const h = Math.floor(total / 3600);
  const ss = s.toString().padStart(2, "0");
  if (h > 0) return `${h}:${m.toString().padStart(2, "0")}:${ss}`;
  return `${m}:${ss}`;
}

/** Shared sync bus for the multi-camera video array.
 *
 *  Each video (grid tiles + the optional zoom overlay) registers into a
 *  single ``Map<id, HTMLVideoElement>`` via ``register``. Public
 *  actions (``togglePlay``, ``seek``) iterate the map, so all cameras
 *  move together. Duration is tracked per-id so a mismatched dataset
 *  still reports a coherent max across the array.
 */
interface VideoArraySync {
  playing: boolean;
  currentTime: number;
  duration: number;
  register: (id: string, el: HTMLVideoElement | null) => void;
  reportDuration: (id: string, d: number) => void;
  reportMasterTime: (t: number) => void;
  reportEnded: () => void;
  play: () => void;
  pause: () => void;
  togglePlay: () => void;
  seek: (t: number) => void;
  reset: () => void;
}

function useVideoArraySync(): VideoArraySync {
  const [playing, setPlaying] = useState(false);
  const [currentTime, setCurrentTime] = useState(0);
  const [durations, setDurations] = useState<Record<string, number>>({});

  // Refs shadow state so the register callback (created once) sees the
  // latest values without needing to be re-created on every tick.
  const playingRef = useRef(playing);
  playingRef.current = playing;
  const currentTimeRef = useRef(currentTime);
  currentTimeRef.current = currentTime;
  // Duration is derived state (max of reported per-tile durations);
  // shadow it via a ref for the play()/end-of-video guard below.
  const durationRef = useRef(0);

  const refs = useRef<Map<string, HTMLVideoElement>>(new Map());

  const reportDuration = useCallback((id: string, d: number) => {
    if (!Number.isFinite(d) || d <= 0) {
      setDurations((prev) => {
        if (!(id in prev)) return prev;
        const next = { ...prev };
        delete next[id];
        return next;
      });
      return;
    }
    setDurations((prev) => (prev[id] === d ? prev : { ...prev, [id]: d }));
  }, []);

  const reset = useCallback(() => {
    playingRef.current = false;
    currentTimeRef.current = 0;
    durationRef.current = 0;
    setPlaying(false);
    setCurrentTime(0);
    setDurations({});
  }, []);

  const register = useCallback((id: string, el: HTMLVideoElement | null) => {
    if (el === null) {
      refs.current.delete(id);
      setDurations((prev) => {
        if (!(id in prev)) return prev;
        const next = { ...prev };
        delete next[id];
        return next;
      });
      return;
    }
    const prev = refs.current.get(id);
    refs.current.set(id, el);
    // *Only* write ``currentTime`` on a truly fresh registration —
    // same-element re-registration (a stable ref-callback should
    // suppress those, but a parent that inadvertently rebuilds
    // ``setRef`` on each render will fire this path ~15 Hz through
    // the master's timeupdate feedback). Writing here on every tick
    // seeks the video backwards to whatever value React was holding
    // at commit time, one frame stale, which manifests to the user
    // as "playback freezes at the last seek target and only twitches
    // between two frames." The instrumented diagnostic saw 1583
    // writes in 3 s of "playback" on a single tile.
    if (prev === el) return;
    if (Number.isFinite(el.duration) && el.duration > 0) {
      reportDuration(id, el.duration);
    } else {
      reportDuration(id, Number.NaN);
    }
    // Only sync the fresh element's currentTime if it has drifted
    // meaningfully. Autoplay-blocked mounts land with currentTime=0
    // and shared state might already be several seconds in, in
    // which case we do want to catch up.
    try {
      if (Math.abs(el.currentTime - currentTimeRef.current) > 0.3) {
        el.currentTime = currentTimeRef.current;
      }
    } catch {
      // Some browsers reject seeking before metadata; ignore.
    }
    if (playingRef.current) {
      void el.play().catch(() => {
        // Autoplay may be blocked; user can click play manually.
      });
    } else {
      el.pause();
    }
  }, [reportDuration]);

  const reportMasterTime = useCallback((t: number) => {
    setCurrentTime(t);
  }, []);

  // Apply playing state to every currently registered element.
  useEffect(() => {
    for (const v of refs.current.values()) {
      if (playing) {
        void v.play().catch(() => {});
      } else {
        v.pause();
      }
    }
  }, [playing]);

  const seek = useCallback((t: number) => {
    setCurrentTime(t);
    for (const v of refs.current.values()) {
      try {
        v.currentTime = t;
      } catch {
        // See register(): pre-metadata seek can throw on some browsers.
      }
    }
  }, []);

  // pause/play both touch the ``<video>`` elements *synchronously*
  // in addition to updating React state. The effect that iterates
  // ``refs`` on ``playing`` change fires one commit later — 15-30 ms
  // — and a 21-tile grid at 15 fps can slip ~5-30 rvfc frames past
  // that window. The user's headline ask was "drag pauses
  // immediately"; the effect is idempotent so calling it again on
  // the next commit is harmless.
  const pause = useCallback(() => {
    setPlaying(false);
    for (const v of refs.current.values()) {
      try {
        v.pause();
      } catch {}
    }
  }, []);

  // ``play()`` handles the "user hit play after the video ended"
  // case by rewinding to 0 first — every mainstream player does
  // this, so leaving currentTime pinned at duration and just
  // flipping ``playing`` back to true (which yields no visible
  // advance) would be surprising.
  const play = useCallback(() => {
    if (
      durationRef.current > 0 &&
      currentTimeRef.current >= durationRef.current - 0.05
    ) {
      setCurrentTime(0);
      for (const v of refs.current.values()) {
        try {
          v.currentTime = 0;
        } catch {}
      }
    }
    setPlaying(true);
    for (const v of refs.current.values()) {
      void v.play().catch(() => {});
    }
  }, []);

  const togglePlay = useCallback(() => {
    if (playingRef.current) pause();
    else play();
  }, [pause, play]);

  // Master's onEnded → flip ``playing`` to false so the button
  // reflects reality (was still showing ❚❚ pre-fix even though
  // every video had already hit its own last frame). Also snap
  // ``currentTime`` to ``duration``: Chrome's last ``timeupdate``
  // before an ``ended`` event lands at ~duration - keyframe_gap
  // rather than exactly at duration, which meant the derived
  // ``atEnd = ct >= dur - 0.05`` check stayed false and the button
  // showed ▶ (paused) instead of ↻ (replay).
  const reportEnded = useCallback(() => {
    setPlaying(false);
    if (durationRef.current > 0) setCurrentTime(durationRef.current);
  }, []);

  const duration = useMemo(() => {
    if (ZOOM_REF_ID in durations) return durations[ZOOM_REF_ID];
    const vals = Object.values(durations);
    return vals.length === 0 ? 0 : Math.max(...vals);
  }, [durations]);
  durationRef.current = duration;

  return {
    playing,
    currentTime,
    duration,
    register,
    reportDuration,
    reportMasterTime,
    reportEnded,
    play,
    pause,
    togglePlay,
    seek,
    reset,
  };
}

function VideoGridPreview({
  baseUrl,
  handleId,
  memberGlob,
  dirAbsolutePath,
  producingNode,
  entryLabel,
}: VideoGridProps) {
  const background = useVideoBackground();
  const [state, setState] = useState<
    { kind: "loading" } | { kind: "ok"; summary: HandleSummary } | { kind: "err"; message: string }
  >({ kind: "loading" });
  const reconnectTick = useReconnectTick();
  const retry = useRetryTick();

  useEffect(() => {
    let cancelled = false;
    setState({ kind: "loading" });
    (async () => {
      try {
        const summary = await getHandleSummary(handleId);
        if (!cancelled) setState({ kind: "ok", summary });
      } catch (e) {
        if (!cancelled) setState({ kind: "err", message: (e as Error).message });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [handleId, reconnectTick, retry.tick]);

  const videoEntries = useMemo(() => {
    if (state.kind !== "ok") return [];
    return filterEntries(state.summary.fields.entries ?? [], memberGlob);
  }, [state, memberGlob]);

  const [gridRef, gridW] = useElementWidth();
  const layout = useMemo(
    () => computeGridLayout(videoEntries.length, gridW, null),
    [videoEntries.length, gridW],
  );

  const sync = useVideoArraySync();
  const { reset: resetSync } = sync;
  const [zoomedIdx, setZoomedIdx] = useState<number | null>(null);
  const [hovered, setHovered] = useState(false);

  // Reset zoom + sync when the entry set changes (e.g. handle switch).
  useEffect(() => {
    setZoomedIdx(null);
    resetSync();
  }, [handleId, baseUrl, resetSync]);

  // Esc key exits zoom mode without needing to reach the ← pill.
  useEffect(() => {
    if (zoomedIdx === null) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setZoomedIdx(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [zoomedIdx]);

  useVideoArrayKeyboard(sync, hovered);

  if (state.kind === "loading") {
    return (
      <div style={PREVIEW_SHELL}>
        <Status text="loading directory…" kind="loading" />
      </div>
    );
  }
  if (state.kind === "err") {
    return (
      <div style={PREVIEW_SHELL} data-preview-load-failed="">
        <Status text={`load failed: ${state.message}`} kind="error" />
        <div style={{ textAlign: "center", marginTop: 4 }}>
          <RetryLink onRetry={retry.bump} />
        </div>
      </div>
    );
  }
  if (videoEntries.length === 0) {
    return (
      <div style={PREVIEW_SHELL}>
        <Status text="no matching video files" kind="info" />
      </div>
    );
  }

  const zoomEntry = zoomedIdx !== null ? videoEntries[zoomedIdx] : null;

  return (
    <div
      className="hl-video-preview"
      data-video-background={background}
      data-hl-video-array=""
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
      style={{
        ...PREVIEW_SHELL,
        position: "relative",
        overflow: "hidden",
        display: "flex",
        flexDirection: "column",
        gap: 6,
      }}
    >
      <div
        style={{
          position: "relative",
          overflow: "hidden",
          // While zoomed, grow the grid area to a comfortable canvas
          // for the enlarged video. Sparse arrays with a naturally
          // short grid gain vertical room; dense arrays keep theirs.
          minHeight: zoomedIdx !== null ? ZOOM_MIN_H : undefined,
        }}
      >
        <div
          ref={gridRef}
          data-hl-video-grid=""
          data-hl-cols={layout.cols}
          data-hl-tile-count={videoEntries.length}
          style={{
            display: "grid",
            gridTemplateColumns: `repeat(${layout.cols}, 1fr)`,
            gap: GRID_GAP,
            overflow: "hidden",
          }}
        >
          {videoEntries.map((entry, idx) => (
            <VideoTile
              key={entry.name}
              baseUrl={baseUrl}
              entry={entry}
              // Grid tile 0 is master while nothing is zoomed. When
              // zoomed, master handoff goes to the zoom overlay so its
              // playback ticks the shared bar (the grid videos keep
              // playing invisibly for a smooth back-transition).
              isMaster={zoomedIdx === null && idx === 0}
              sync={sync}
              onZoom={() => setZoomedIdx(idx)}
              label={entryLabel ? entryLabel(entry.name) : null}
              showResolution={videoEntries.length === 1 && zoomedIdx === null}
            />
          ))}
        </div>
        {zoomEntry !== null && (
          <ZoomOverlay
            baseUrl={baseUrl}
            entry={zoomEntry}
            sync={sync}
            onClose={() => setZoomedIdx(null)}
            dirAbsolutePath={dirAbsolutePath}
            producingNode={producingNode}
          />
        )}
        <VideoBackgroundButton mode={background} />
      </div>
      <VideoArrayControls sync={sync} />
    </div>
  );
}

interface TileProps {
  baseUrl: string;
  entry: HandleSummaryEntry;
  isMaster: boolean;
  sync: VideoArraySync;
  onZoom: () => void;
  // Optional pill drawn bottom-left. See ``VideoGridProps.entryLabel``.
  label?: string | null;
  showResolution?: boolean;
}

/**
 * A dense video array must not turn every tile into a network request at
 * mount.  Native ``<video preload=metadata>`` and its ``poster`` both consume
 * the browser's same-origin connection slots; an 80-camera grid could thus
 * queue a subsequent user dispatch for seconds. Start the master right away;
 * the rest become video streams only after explicit hover. Inactive tiles use
 * ``LazyThumb``, whose view-gating and separate two-request pool protect both
 * browser sockets and the fileserver.
 */
function useDeferredVideoActivation(eager: boolean) {
  const [active, setActive] = useState(eager);

  useEffect(() => {
    if (eager) setActive(true);
  }, [eager]);

  return { active, activate: () => setActive(true) };
}

function VideoTile({ baseUrl, entry, isMaster, sync, onZoom, label, showResolution }: TileProps) {
  // Build the same-origin URLs. ``baseUrl`` is the dir's ``/proxy/{node}/{sub}``.
  // Thumb + preview endpoints are separate node routes rooted at the
  // same ``/proxy/{node}`` prefix.
  const [nodeRoot, dirSub] = useMemo(() => splitProxyBase(baseUrl), [baseUrl]);
  // ``entry.name`` can carry ``/`` when we flattened an arrayed layout
  // (see filterEntries). Encode per segment so the slash survives.
  const encodedEntry = encodePathSegments(entry.name);
  const memberSub = `${dirSub}/${encodedEntry}`;
  const thumbUrl = `${nodeRoot}/_thumb/${THUMB_W}x${THUMB_H}/${memberSub}?at=${THUMB_AT_SECONDS}&unpadded=true`;
  // Grid tiles stream the low-res proxy (see PREVIEW_W/H/FPS above and
  // the node's ``/_preview`` endpoint). The full-res source is only
  // used by the ZoomOverlay, which decodes exactly one video at a
  // time.
  const previewUrl = `${nodeRoot}/_preview/${PREVIEW_W}x${PREVIEW_H}/${memberSub}?fps=${PREVIEW_FPS}&v=3-contain-even`;
  const deferred = useDeferredVideoActivation(isMaster);

  const size = entry.size_bytes ?? 0;
  const tooltip = `${entry.name} · ${humanBytes(size)}`;

  // Ref-callback identity MUST be stable across parent re-renders.
  // The parent's ``sync`` object is a fresh literal each render (its
  // ``currentTime`` field is reactive state that ticks ~15 Hz through
  // the master's timeupdate). Putting ``sync`` in the useCallback
  // deps would rebuild ``setRef`` on every tick; React then detaches
  // (setRef(null)) + reattaches (setRef(el)) the ref on the video
  // element, which in the old code called ``sync.register(id, el)``
  // and wrote ``currentTime = currentTimeRef.current`` — a
  // one-frame-stale rewind that ground playback to a halt. A ref
  // indirection to the LATEST sync keeps setRef stable while still
  // reading the current callbacks off the bus.
  const syncRef = useRef(sync);
  syncRef.current = sync;
  const vidRef = useRef<HTMLVideoElement | null>(null);
  const setRef = useCallback(
    (el: HTMLVideoElement | null) => {
      vidRef.current = el;
      syncRef.current.register(entry.name, el);
    },
    [entry.name],
  );

  return (
    <div
      data-hl-tile={entry.name}
      title={tooltip}
      onClick={onZoom}
      onPointerEnter={deferred.activate}
      style={{
        position: "relative",
        aspectRatio: "16 / 9",
        background: "transparent",
        borderRadius: "var(--radius-sm)",
        overflow: "hidden",
        border: "1px solid var(--border, rgba(255,255,255,0.08))",
        cursor: "zoom-in",
      }}
    >
      {deferred.active ? (
        <PreviewQualityVideo
          activeRef={setRef}
          showResolution={showResolution}
          preview={previewUrl}
          source={`${baseUrl.replace(/\/$/, "")}/${encodedEntry}`}
          poster={thumbUrl}
          muted
          playsInline
          preload="metadata"
          onLoadedMetadata={(e) => {
            const el = e.currentTarget;
            syncRef.current.reportDuration(entry.name, el.duration);
          }}
          onDurationChange={(e) => {
            syncRef.current.reportDuration(entry.name, e.currentTarget.duration);
          }}
          onEmptied={() => {
            syncRef.current.reportDuration(entry.name, Number.NaN);
          }}
          onTimeUpdate={
            isMaster
              ? (e) => syncRef.current.reportMasterTime(e.currentTarget.currentTime)
              : undefined
          }
          onEnded={isMaster ? () => syncRef.current.reportEnded() : undefined}
          style={{
            display: "block",
            width: "100%",
            height: "100%",
            objectFit: "contain",
            background: "var(--video-background)",
            pointerEvents: "none",
          }}
        />
      ) : (
        <LazyThumb
          src={thumbUrl}
          alt={entry.name}
          style={{
            display: "block",
            width: "100%",
            height: "100%",
            objectFit: "contain",
            background: "var(--video-background)",
            pointerEvents: "none",
          }}
        />
      )}

      {label && (
        <div
          data-hl-tile-label={label}
          style={{
            position: "absolute",
            bottom: 4,
            left: 4,
            padding: "1px 6px",
            background: "rgba(0,0,0,0.55)",
            color: "#fff",
            fontSize: 10,
            fontFamily: "var(--font-mono)",
            fontWeight: 600,
            letterSpacing: "0.02em",
            borderRadius: "var(--radius-sm)",
            pointerEvents: "none",
          }}
        >
          {label}
        </div>
      )}
    </div>
  );
}

interface ZoomOverlayProps {
  baseUrl: string;
  entry: HandleSummaryEntry;
  sync: VideoArraySync;
  onClose: () => void;
  // For the top-right "Open in Cocoder" button. Undefined dirPath / null
  // producing node = button hides.
  dirAbsolutePath?: string;
  producingNode?: ComputeNode | null;
}

function ZoomOverlay({
  baseUrl,
  entry,
  sync,
  onClose,
  dirAbsolutePath,
  producingNode,
}: ZoomOverlayProps) {
  const [nodeRoot, dirSub] = useMemo(() => splitProxyBase(baseUrl), [baseUrl]);
  // Nested (arrayed) entry names carry ``/``; encode per-segment.
  const encodedEntry = encodePathSegments(entry.name);
  const videoUrl = `${baseUrl.replace(/\/$/, "")}/${encodedEntry}`;
  const thumbSub = `${dirSub}/${encodedEntry}`;
  const thumbUrl = `${nodeRoot}/_thumb/${THUMB_W}x${THUMB_H}/${thumbSub}?at=${THUMB_AT_SECONDS}&unpadded=true`;

  // Same stable-setRef pattern as VideoTile — see comment there for
  // why the ref indirection matters.
  const syncRef = useRef(sync);
  syncRef.current = sync;
  const setRef = useCallback(
    (el: HTMLVideoElement | null) => syncRef.current.register(ZOOM_REF_ID, el),
    [],
  );

  return (
    <div
      data-hl-zoom-overlay=""
      style={{
        position: "absolute",
        inset: 0,
        background: "#000",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
      }}
    >
      <PreviewQualityVideo
        activeRef={setRef}
        showResolution
        source={videoUrl}
        preview={mediaVariant(videoUrl, "_preview", `${PREVIEW_W}x${PREVIEW_H}`, `fps=${PREVIEW_FPS}&v=3-contain-even`)}
        poster={thumbUrl}
        muted
        playsInline
        preload="metadata"
        onLoadedMetadata={(e) => syncRef.current.reportDuration(ZOOM_REF_ID, e.currentTarget.duration)}
        onDurationChange={(e) => syncRef.current.reportDuration(ZOOM_REF_ID, e.currentTarget.duration)}
        onEmptied={() => syncRef.current.reportDuration(ZOOM_REF_ID, Number.NaN)}
        // Zoom is master while active — see VideoGridPreview render.
        onTimeUpdate={(e) => syncRef.current.reportMasterTime(e.currentTarget.currentTime)}
        onEnded={() => syncRef.current.reportEnded()}
        style={{
          display: "block",
          width: "100%",
          height: "100%",
          objectFit: "contain",
          background: "var(--video-background)",
        }}
      />

      <button
        type="button"
        onClick={onClose}
        data-tooltip="返回网格" aria-label="返回网格" aria-description="back to grid (Esc)"
        data-hl-zoom-back=""
        style={{
          position: "absolute",
          top: 6,
          left: 6,
          display: "inline-flex",
          alignItems: "center",
          gap: 4,
          height: 24,
          padding: "0 10px",
          background: "rgba(0,0,0,0.55)",
          color: "#fff",
          border: "1px solid rgba(255,255,255,0.18)",
          borderRadius: "var(--radius-pill)",
          fontSize: 11,
          fontWeight: 500,
          cursor: "pointer",
          backdropFilter: "blur(2px)",
        }}
      >
        ← back
      </button>
      <div
        style={{
          position: "absolute",
          top: 6,
          right: 6,
          display: "inline-flex",
          alignItems: "center",
          gap: 6,
          maxWidth: "60%",
        }}
      >
        <div
          style={{
            padding: "2px 8px",
            background: "rgba(0,0,0,0.55)",
            color: "#fff",
            border: "1px solid rgba(255,255,255,0.18)",
            borderRadius: "var(--radius-pill)",
            fontSize: 10,
            fontFamily: "var(--font-mono)",
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
          title={entry.name}
        >
          {entry.name}
        </div>
        {dirAbsolutePath && (
          <OpenInCocoderButton
            path={`${dirAbsolutePath.replace(/\/$/, "")}/${entry.name}`}
            computeNode={producingNode ?? null}
            onDark
          />
        )}
      </div>
    </div>
  );
}

interface ControlsProps {
  sync: VideoArraySync;
}

/** Shared playback bar: play/pause + scrub + ``current / total`` time.
 *
 *  Drives every video registered on the sync bus. Slider is disabled
 *  until at least one video has reported duration, otherwise a
 *  ``max=0`` range is meaningless. Numeric label uses tabular figures
 *  so it doesn't jitter as digits change.
 */
function VideoArrayControls({ sync }: ControlsProps) {
  const disabled = sync.duration <= 0;
  const progress = useVideoProgress(sync.duration, sync.seek);

  // Track the pre-drag playing state so pointerup can restore it —
  // matches YouTube / Vimeo / QuickTime: drag pauses immediately,
  // release resumes if the user had been playing. The refs mean the
  // window-level pointerup handler doesn't need ``sync`` in its deps
  // (would otherwise reattach on every timeupdate tick).
  const syncRef = useRef(sync);
  syncRef.current = sync;
  const wasPlayingRef = useRef(false);
  const draggingRef = useRef(false);

  // Local drag position. ``<input type=range>`` was a *controlled*
  // input driven by ``sync.currentTime`` — during a fast drag on a
  // 21-tile grid the ``onChange → sync.seek → 21× v.currentTime =
  // t → setCurrentTime`` chain hits ~485 currentTime writes/sec.
  // Real browsers can't commit React state fast enough under that
  // load, so React resets the DOM ``value`` to the last committed
  // ``sync.currentTime`` while the user is still dragging — the
  // browser's native drag tracking gets fought and the thumb
  // visibly sticks. Rendering the slider from ``dragValue`` while
  // ``dragValue !== null`` decouples the thumb from that chain: the
  // browser owns the thumb position during the drag, and React only
  // shows it *after* the release lands a real ``sync.currentTime``.
  const [dragValue, setDragValue] = useState<number | null>(null);

  // rAF-throttle the actual video seeks during drag. Without this
  // every ~16 ms input event fired a full 21-tile seek storm; with
  // it we coalesce to one seek per animation frame regardless of
  // how many input events land in between. Sync bar / scrub-preview
  // still feels 60 Hz because ``dragValue`` updates on every event.
  const rafRef = useRef<number | null>(null);
  const scrubTargetRef = useRef<number>(0);
  const flushScrub = useCallback(() => {
    rafRef.current = null;
    syncRef.current.seek(scrubTargetRef.current);
  }, []);

  // pointerup can fire outside the slider (user drags off the bar
  // then releases), so listen at window level. Attached once — the
  // handler reads the latest sync via syncRef.
  useEffect(() => {
    const onUp = () => {
      if (!draggingRef.current) return;
      draggingRef.current = false;
      // Flush any pending rAF seek, then commit the final drag
      // position so every registered video lands on the exact
      // release point (the throttled writes might have skipped it).
      if (rafRef.current !== null) {
        cancelAnimationFrame(rafRef.current);
        flushScrub();
      }
      // ``sync.seek`` set ``sync.currentTime = finalV`` on the same
      // event tick, so releasing ``dragValue`` in the same batch
      // makes React re-render with the slider still at finalV —
      // no jump.
      setDragValue(null);
      if (wasPlayingRef.current) syncRef.current.play();
    };
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
    window.addEventListener("blur", onUp);
    return () => {
      if (rafRef.current !== null) cancelAnimationFrame(rafRef.current);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
      window.removeEventListener("blur", onUp);
    };
  }, [flushScrub]);

  const atEnd = sync.duration > 0 && sync.currentTime >= sync.duration - 0.05;
  const sliderValue =
    dragValue !== null ? dragValue : Math.min(sync.currentTime, sync.duration || 0);

  const change = (value: number, moved = false) => {
    scrubTargetRef.current = value;
    progress.change(value, moved);
    if (!draggingRef.current) {
      syncRef.current.seek(value);
      return;
    }
    setDragValue(value);
    if (rafRef.current === null) rafRef.current = requestAnimationFrame(flushScrub);
  };

  return (
    <div
      data-hl-controls=""
      className="nodrag nopan"
      style={{
        display: "flex",
        alignItems: "center",
        gap: 8,
        padding: "2px 2px 0",
        color: "var(--text-on-dark)",
        fontSize: 11,
      }}
    >
      {progress.bridge}
      <button
        type="button"
        onClick={sync.togglePlay}
        disabled={disabled}
        data-tooltip={sync.playing ? "暂停" : atEnd ? "重新播放" : "播放"} aria-label={sync.playing ? "暂停" : atEnd ? "重新播放" : "播放"} aria-description={sync.playing ? "pause (space)" : atEnd ? "replay (space)" : "play (space)"}
        data-hl-play=""
        data-hl-state={sync.playing ? "playing" : atEnd ? "ended" : "paused"}
        className="nodrag nopan"
        style={{
          width: 28,
          height: 28,
          flexShrink: 0,
          padding: 0,
          background: "transparent",
          border: "1px solid var(--inverse-muted, rgba(255,255,255,0.35))",
          borderRadius: "50%",
          color: "var(--text-on-dark)",
          cursor: disabled ? "default" : "pointer",
          opacity: disabled ? 0.4 : 1,
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
          fontSize: sync.playing ? 10 : 12,
          lineHeight: 1,
        }}
      >
        {sync.playing ? "❚❚" : atEnd ? "↻" : "▶"}
      </button>
      <input
        type="range"
        min={0}
        max={Math.max(sync.duration, 0.01)}
        step={0.01}
        value={sliderValue}
        disabled={disabled}
        onChange={event => change(event.currentTarget.valueAsNumber)}
        data-hl-scrub=""
        data-tooltip="跳转播放位置"
        aria-label="播放进度"
        className="nodrag nopan"
        {...videoSliderGesture({
          change,
          finish: progress.finish,
          start(slider, id, control) {
            progress.start(slider, id, control);
            draggingRef.current = true;
            wasPlayingRef.current = syncRef.current.playing;
            if (syncRef.current.playing) syncRef.current.pause();
            setDragValue(syncRef.current.currentTime);
            scrubTargetRef.current = syncRef.current.currentTime;
          },
        })}
        style={{
          touchAction: "none",
          flex: 1,
          minWidth: 0,
          cursor: disabled ? "default" : "pointer",
          accentColor: "var(--info, #4aa3ff)",
        }}
      />
      <span
        style={{
          fontFamily: "var(--font-mono)",
          fontVariantNumeric: "tabular-nums",
          minWidth: 92,
          whiteSpace: "nowrap",
          flexShrink: 0,
          textAlign: "right",
          color: "var(--inverse-muted)",
        }}
      >
        {formatTime(sync.currentTime)} /{" "}
        <span data-hl-video-duration="" aria-label="视频总时长">
          {formatVideoDuration(sync.duration)}
        </span>
      </span>
    </div>
  );
}

/** Keyboard shortcuts on the preview area.
 *
 *   space   toggle play/pause
 *   ←       jump back 5 s
 *   →       jump forward 5 s
 *
 *  Gated by hover so shortcuts don't fire while the user is somewhere
 *  else on the canvas, and by the active-element check so typing in
 *  the workflow name / a form input doesn't accidentally scrub the
 *  video. Also runs on the capture phase so a slider-focused arrow
 *  key gets our +/- 5 s jump instead of the browser's step-by-0.01 s
 *  default.
 */
const KEYBOARD_SEEK_STEP = 5;

function useVideoArrayKeyboard(sync: VideoArraySync, hovered: boolean): void {
  const syncRef = useRef(sync);
  syncRef.current = sync;

  useEffect(() => {
    if (!hovered) return;
    const onKey = (e: KeyboardEvent) => {
      const active = document.activeElement as HTMLElement | null;
      if (active?.closest(".hl-video-background-button")) return;
      const tag = active?.tagName?.toLowerCase();
      if (
        tag === "input" &&
        (active as HTMLInputElement | null)?.type !== "range"
      ) {
        return;
      }
      if (tag === "textarea" || active?.isContentEditable) return;

      if (e.key === " " || e.code === "Space") {
        e.preventDefault();
        syncRef.current.togglePlay();
        return;
      }
      if (e.key === "ArrowLeft") {
        e.preventDefault();
        const s = syncRef.current;
        s.seek(Math.max(0, s.currentTime - KEYBOARD_SEEK_STEP));
        return;
      }
      if (e.key === "ArrowRight") {
        e.preventDefault();
        const s = syncRef.current;
        const cap = s.duration > 0 ? s.duration : Infinity;
        s.seek(Math.min(cap, s.currentTime + KEYBOARD_SEEK_STEP));
      }
    };
    // Capture phase so a slider-focused arrow key gets us first
    // instead of the browser's step-by-``step`` (0.01 s) default.
    window.addEventListener("keydown", onKey, { capture: true });
    return () => window.removeEventListener("keydown", onKey, { capture: true });
  }, [hovered]);
}

/** Split a ``/proxy/{node}/{sub}`` URL into its node prefix and sub-path.
 *
 *  Returns ``[nodeRoot, sub]`` where ``nodeRoot`` is
 *  ``/proxy/{node_id}`` and ``sub`` is the remaining directory path with
 *  no leading slash. We need this so the video-grid tile can construct a
 *  sibling ``/_thumb/…`` URL rooted at the same node. If the URL doesn't
 *  match the expected shape (e.g. dev-mode absolute URL) we fall back to
 *  a best-effort split at the last ``/``.
 */
function splitProxyBase(url: string): [string, string] {
  const m = /^(.*\/proxy\/[^/]+)\/(.*)$/.exec(url.replace(/\/$/, ""));
  if (m) return [m[1], m[2]];
  const idx = url.lastIndexOf("/");
  return idx > 0 ? [url.slice(0, idx), url.slice(idx + 1)] : [url, ""];
}

// ---------------------------------------------------------------------------
// FrameStripPreview: dense stack for a ``arrayed<image>`` dir.
//
// Layout: N overlapping cards laid out in a single row (like a fanned
// stack of playing cards), followed by a ``count · WxH`` metadata line.
// No scrollbar — the canvas viewport already fights scroll events, and
// the ask was a small at-a-glance affordance, not a paged gallery.
//
// Data path
// ~~~~~~~~~
//   Frame filenames follow the pack contract: ``frames/frame_{i:06d}.png``
//   where ``i`` runs 0..N-1 contiguously. We don't need a directory
//   listing — we probe.
//
//   * Count: exponential-then-binary probe using Range-GET on
//     ``frames/frame_{i:06d}.png`` (bytes=0-0 → 206 exists / 404 absent).
//     Range-GET is used instead of HEAD because the node fileserver's
//     catch-all only registers ``@app.get("/{sub:path}")`` — HEAD
//     returns 404. Also cheaper than a full GET.
//   * First-frame dims: one 32-byte Range-GET, then parse the PNG IHDR.
//   * Thumbnails: reuse the existing ``/_thumb/{W}x{H}/{sub}?at=0``
//     endpoint. ffmpeg accepts PNG input; ``at=0`` is a no-op on stills.
//     Node caches by (path, mtime, dims, at) so revisits are free.
//
// Sampled indices
// ~~~~~~~~~~~~~~~
//   With N total frames and STRIP_MAX_CARDS visible cards, we sample
//   evenly across the sequence rather than showing only the first few
//   — a viewer that always shows frames 0..5 of a 500-frame clip is
//   misleading. The last card sample is always the terminal frame, so
//   "how does the tail look" is answerable at a glance.
// ---------------------------------------------------------------------------

// Cap for the visible cards. Six matches the ~340 px expand-slot width
// at the chosen tile dims + overlap. Bumping this without also
// widening the node would just clip the tail.
const STRIP_MAX_CARDS = 6;

// Card dims (CSS px). 16:9 to mirror the video-grid tile shape and to
// match how source frames usually land (1920×1080, 1280×720, …). The
// server letterboxes non-16:9 sources — same as the grid tile does.
const STRIP_TILE_W = 96;
const STRIP_TILE_H = Math.round((STRIP_TILE_W * 9) / 16); // 54

// Overlap per adjacent card (CSS px). ``STRIP_TILE_W - STRIP_OVERLAP`` is
// how much of each earlier card is still visible under its neighbour.
// 32 px lets six cards fit in ~416 px total, leaving room for the +N
// badge and border.
const STRIP_OVERLAP = 32;

// Server-side thumb dims. 2× the CSS size so retina panels stay crisp;
// still tiny (~5-8 KiB each) versus the 1-3 MiB raw PNG.
const STRIP_THUMB_W = STRIP_TILE_W * 2;
const STRIP_THUMB_H = STRIP_TILE_H * 2;

// Upper bound for the count probe. Frame filenames are 6-digit padded
// (``frame_999999.png`` is the pack's implicit ceiling), so this cap
// mostly exists to bound the worst case when a future pack starts
// dropping many more frames than we've seen.
const STRIP_COUNT_MAX = 200_000;

/** Pad a 0-indexed frame number to the 6-digit form the pack writes. */
function frameName(idx: number): string {
  return `frame_${idx.toString().padStart(6, "0")}.png`;
}

/** Range-GET the first byte of a sub-path — 206 iff it exists.
 *
 *  We use this instead of ``HEAD`` because the node fileserver only
 *  registers the catch-all under ``@app.get(...)`` — HEAD hits FastAPI's
 *  default and comes back 404 for every path. A 1-byte Range GET is
 *  ~free (the server never sends more than the requested byte) and
 *  survives whether or not the intermediate proxy rewrites HEAD.
 *
 *  Probe requests fire in bursts (image-array counters walk ~30 of
 *  these against one dir at mount time). The default ``resilientFetch``
 *  budget of 6 retries × 30 s makes a genuine transient blip during a
 *  page refresh mushroom into a 3-minute retry storm. We cap probes
 *  to 2 total attempts with tight backoff — a probe is naturally
 *  cheap to re-fire from the caller if the whole preview mounts anew,
 *  so we don't need the "long retry until the gateway comes back"
 *  budget here.
 */
async function probeExists(url: string, signal: AbortSignal): Promise<boolean> {
  const r = await resilientFetch(
    url,
    {
      method: "GET",
      headers: { Range: "bytes=0-0" },
      signal,
    },
    { retries: 2, baseDelayMs: 200, maxDelayMs: 800 },
  );
  return r.status === 206 || r.ok;
}

/** Find the number of frames by exponential-then-binary probe.
 *
 *  Exponential phase doubles the probe index until we hit an absence
 *  (or the guard cap). Binary phase then narrows to the exact
 *  transition. Worst case for a 50-frame sequence: ~11 requests. For a
 *  10k sequence: ~27 requests. All fetches are 1-byte Range-GETs so
 *  the total bytes moved is negligible.
 *
 *  Assumes the ``frame_XXXXXX.png`` sequence is contiguous from index
 *  0 — that's the pack contract. A hole in the middle would fool this,
 *  but the pack never writes one.
 */
async function probeFrameCount(
  frameUrl: (idx: number) => string,
  signal: AbortSignal,
): Promise<number> {
  // Empty dir guard: if frame 0 is missing we're not looking at a
  // image-array layout at all, so bail with 0.
  if (!(await probeExists(frameUrl(0), signal))) return 0;

  // Exponential phase: 1, 2, 4, 8, … until a probe misses.
  let lo = 0;
  let hi = 1;
  while (hi < STRIP_COUNT_MAX) {
    if (!(await probeExists(frameUrl(hi), signal))) break;
    lo = hi;
    hi = Math.min(hi * 2, STRIP_COUNT_MAX);
  }
  if (hi === STRIP_COUNT_MAX && (await probeExists(frameUrl(hi), signal))) {
    // Sequence exceeded the guard cap — return the cap; the strip will
    // show it as ``≥ STRIP_COUNT_MAX``.
    return STRIP_COUNT_MAX + 1;
  }

  // Binary phase: [lo, hi) with lo known-exists, hi known-absent.
  while (hi - lo > 1) {
    const mid = (lo + hi) >>> 1;
    if (await probeExists(frameUrl(mid), signal)) {
      lo = mid;
    } else {
      hi = mid;
    }
  }
  return lo + 1;
}

/** Fetch the first 32 bytes of a PNG and parse the IHDR width/height. */
async function fetchPngDims(
  url: string,
  signal: AbortSignal,
): Promise<{ width: number; height: number } | null> {
  // Same rationale as ``probeExists`` — bursty cheap probe, no need
  // for the default 30 s retry budget.
  const r = await resilientFetch(
    url,
    {
      method: "GET",
      headers: { Range: "bytes=0-31" },
      signal,
    },
    { retries: 2, baseDelayMs: 200, maxDelayMs: 800 },
  );
  if (!r.ok && r.status !== 206) return null;
  const buf = new Uint8Array(await r.arrayBuffer());
  if (buf.byteLength < 24) return null;
  const dv = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
  // PNG magic ``89 50 4E 47 0D 0A 1A 0A``.
  if (
    dv.getUint32(0) !== 0x89504e47 ||
    dv.getUint32(4) !== 0x0d0a1a0a
  ) {
    return null;
  }
  // IHDR always begins at offset 16 for a valid PNG (4 length + 4 type
  // + 4 width + 4 height at the start of the chunk data).
  const width = dv.getUint32(16);
  const height = dv.getUint32(20);
  return { width, height };
}

/** Pick ``k`` evenly-spaced indices from ``[0, n-1]`` inclusive at both ends.
 *
 *  Always returns unique, ascending indices. When ``n <= k`` the result
 *  is ``[0..n-1]``.
 */
function sampleIndices(n: number, k: number): number[] {
  if (n <= 0) return [];
  if (n <= k) return Array.from({ length: n }, (_, i) => i);
  const out: number[] = [];
  for (let i = 0; i < k; i += 1) {
    const idx = Math.round((i * (n - 1)) / (k - 1));
    if (out.length === 0 || out[out.length - 1] !== idx) out.push(idx);
  }
  return out;
}

interface FrameStripProps {
  baseUrl: string;
  handleId?: string;
}

/**
 * Return image leaves from an arrayed-image handle summary.  Most frame packs
 * use the fast contiguous ``frame_XXXXXX.png`` convention; diagnostic packs
 * legitimately use semantic names such as ``iter_000100.png``.  This fallback
 * keeps the viewer type-driven rather than making every diagnostic pack adopt
 * a filesystem-shape naming convention.
 */
function summaryImagePaths(summary: HandleSummary): string[] {
  const natural = (a: string, b: string) => a.localeCompare(b, undefined, { numeric: true, sensitivity: "base" });
  const entries = summary.fields.entries ?? [];
  const direct = entries.filter((entry) => !entry.is_dir && SEQUENCE_IMG_RE.test(entry.name)).map((entry) => entry.name);
  if (direct.length > 0) return direct.sort(natural);
  const frames = entries.find((entry) => entry.is_dir && entry.name === "frames");
  return (frames?.children ?? [])
    .filter((entry) => !entry.is_dir && SEQUENCE_IMG_RE.test(entry.name))
    .map((entry) => `frames/${entry.name}`)
    .sort(natural);
}

function FrameStripPreview({ baseUrl, handleId }: FrameStripProps) {
  const [nodeRoot, dirSub] = useMemo(() => splitProxyBase(baseUrl), [baseUrl]);
  const dirBase = baseUrl.replace(/\/$/, "");

  // Post flatten migration: image files sit directly under the handle
  // root; legacy handles keep them under ``frames/``. We probe frame 0
  // at both locations and pick whichever answers, then use the same
  // prefix for the count walk + thumb URLs. Empty prefix on flat
  // handles, ``frames/`` on legacy — that's the only structural
  // difference the viewer needs to handle.
  const [state, setState] = useState<
    | { kind: "loading" }
    | {
        kind: "ok";
        count: number;
        width: number | null;
        height: number | null;
        pathPrefix: string;
        paths?: string[];
      }
    | { kind: "err"; message: string }
  >({ kind: "loading" });

  const reconnectTick = useReconnectTick();
  const retry = useRetryTick();
  useEffect(() => {
    const abort = new AbortController();
    setState({ kind: "loading" });
    (async () => {
      try {
        // Probe the two candidate locations in parallel — one of them
        // costs one 1-byte GET, the other errors out (also 1 request).
        const [flatExists, legacyExists] = await Promise.all([
          probeExists(`${dirBase}/${frameName(0)}`, abort.signal),
          probeExists(`${dirBase}/frames/${frameName(0)}`, abort.signal),
        ]);
        const pathPrefix = flatExists ? "" : legacyExists ? "frames/" : "";
        if (!flatExists && !legacyExists && handleId) {
          const paths = summaryImagePaths(await getHandleSummary(handleId));
          // The cheap IHDR probe is PNG-only; other formats still render
          // through the thumbnail endpoint and the browser in the zoom view.
          const dims = paths.length > 0 && /\.png$/i.test(paths[0])
            ? await fetchPngDims(`${dirBase}/${paths[0]}`, abort.signal)
            : null;
          setState({
            kind: "ok",
            count: paths.length,
            width: dims?.width ?? null,
            height: dims?.height ?? null,
            pathPrefix: "",
            paths,
          });
          return;
        }
        const rawUrl = (idx: number) => `${dirBase}/${pathPrefix}${frameName(idx)}`;
        const [count, dims] = await Promise.all([
          probeFrameCount(rawUrl, abort.signal),
          fetchPngDims(rawUrl(0), abort.signal),
        ]);
        setState({
          kind: "ok",
          count,
          width: dims?.width ?? null,
          height: dims?.height ?? null,
          pathPrefix,
        });
      } catch (e) {
        if (abort.signal.aborted) return;
        setState({ kind: "err", message: (e as Error).message });
      }
    })();
    return () => abort.abort();
  }, [dirBase, handleId, reconnectTick, retry.tick]);

  const pathPrefix = state.kind === "ok" ? state.pathPrefix : "";
  const imagePath = useCallback(
    (idx: number) => (state.kind === "ok" ? state.paths?.[idx] : undefined) ?? `${pathPrefix}${frameName(idx)}`,
    [pathPrefix, state],
  );
  const rawFrameUrl = useCallback(
    (idx: number) => `${dirBase}/${imagePath(idx)}`,
    [dirBase, imagePath],
  );
  const thumbUrl = useCallback(
    (idx: number) =>
      `${nodeRoot}/_thumb/${STRIP_THUMB_W}x${STRIP_THUMB_H}/${dirSub}/${imagePath(idx)}?at=0`,
    [nodeRoot, dirSub, imagePath],
  );

  const [zoomIdx, setZoomIdx] = useState<number | null>(null);
  useEffect(() => {
    if (zoomIdx === null) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setZoomIdx(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [zoomIdx]);

  if (state.kind === "loading") {
    return (
      <div style={PREVIEW_SHELL}>
        <Status text="reading frame sequence…" kind="loading" />
      </div>
    );
  }
  if (state.kind === "err") {
    return (
      <div style={PREVIEW_SHELL}>
        <Status text={`probe failed: ${state.message}`} kind="error" />
        <div style={{ textAlign: "center", marginTop: 4 }}>
          <RetryLink onRetry={retry.bump} />
        </div>
      </div>
    );
  }
  if (state.count === 0) {
    return (
      <div style={PREVIEW_SHELL}>
        <Status text="no images found" kind="info" />
      </div>
    );
  }

  const sampled = sampleIndices(state.count, STRIP_MAX_CARDS);
  const hiddenCount = Math.max(0, state.count - sampled.length);
  const dimsLabel =
    state.width && state.height ? `${state.width}×${state.height}` : null;
  const stripWidth =
    sampled.length === 0
      ? 0
      : STRIP_TILE_W + (sampled.length - 1) * (STRIP_TILE_W - STRIP_OVERLAP);

  return (
    <div
      data-hl-frame-strip=""
      data-hl-frame-count={state.count}
      style={{
        ...PREVIEW_SHELL,
        display: "flex",
        flexDirection: "column",
        gap: 6,
        position: "relative",
        overflow: "hidden",
      }}
    >
      <div
        style={{
          position: "relative",
          height: STRIP_TILE_H + 4,
          width: "100%",
          overflow: "hidden",
        }}
      >
        <div
          style={{
            position: "relative",
            width: stripWidth,
            height: STRIP_TILE_H,
            maxWidth: "100%",
          }}
        >
          {sampled.map((frameIdx, i) => {
            const isLast = i === sampled.length - 1;
            const imageName = imagePath(frameIdx);
            return (
              <button
                type="button"
                key={frameIdx}
                data-hl-frame-card={frameIdx}
                title={`${imageName} (${frameIdx + 1}/${state.count})`}
                onClick={() => setZoomIdx(frameIdx)}
                className="nodrag nopan"
                style={{
                  position: "absolute",
                  left: i * (STRIP_TILE_W - STRIP_OVERLAP),
                  top: 0,
                  width: STRIP_TILE_W,
                  height: STRIP_TILE_H,
                  padding: 0,
                  background: "#000",
                  border: "1px solid rgba(255,255,255,0.18)",
                  borderRadius: "var(--radius-sm)",
                  overflow: "hidden",
                  cursor: "zoom-in",
                  // Later cards paint on top so the fan reads left→right.
                  zIndex: i + 1,
                  boxShadow: "0 1px 3px rgba(0,0,0,0.35)",
                }}
              >
                <QualityImage
                  thumbnail={LazyThumb}
                  source={rawFrameUrl(frameIdx)}
                  className="hl-image-background"
                  src={thumbUrl(frameIdx)}
                  alt={imageName}
                  style={{
                    display: "block",
                    width: "100%",
                    height: "100%",
                    objectFit: "cover",
                    pointerEvents: "none",
                  }}
                />
                {isLast && hiddenCount > 0 && (
                  <div
                    data-hl-frame-more=""
                    style={{
                      position: "absolute",
                      inset: 0,
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "center",
                      background: "rgba(0,0,0,0.55)",
                      color: "#fff",
                      fontSize: 12,
                      fontWeight: 600,
                      fontFamily: "var(--font-mono)",
                      letterSpacing: "0.02em",
                      pointerEvents: "none",
                    }}
                  >
                    +{hiddenCount}
                  </div>
                )}
              </button>
            );
          })}
        </div>
      </div>
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: 8,
          fontSize: 11,
          color: "var(--inverse-muted)",
          fontFamily: "var(--font-mono)",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        <span data-hl-frame-count-label="">
          {state.count > STRIP_COUNT_MAX ? `≥${STRIP_COUNT_MAX}` : state.count} frames
        </span>
        {dimsLabel && (
          <>
            <span aria-hidden style={{ opacity: 0.5 }}>·</span>
            <span>{dimsLabel}</span>
          </>
        )}
      </div>
      {zoomIdx !== null && (
        <FrameZoomOverlay
          url={rawFrameUrl(zoomIdx)}
          index={zoomIdx}
          total={state.count}
          onClose={() => setZoomIdx(null)}
        />
      )}
    </div>
  );
}

function FrameZoomOverlay({
  url,
  index,
  total,
  onClose,
}: {
  url: string;
  index: number;
  total: number;
  onClose: () => void;
}) {
  return (
    <div
      data-hl-frame-zoom=""
      style={{
        position: "absolute",
        inset: 0,
        background: "#000",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        zIndex: 10,
      }}
    >
      <QualityImage
        className="hl-image-background"
        source={url}
        src={mediaVariant(url, "_thumb", "480x320", "at=0&unpadded=true")}
        alt={`frame ${index}`}
        style={{
          display: "block",
          maxWidth: "100%",
          maxHeight: "100%",
          objectFit: "contain",
        }}
      />
      <button
        type="button"
        onClick={onClose}
        data-tooltip="返回缩略图" aria-label="返回缩略图" aria-description="back to strip (Esc)"
        data-hl-frame-zoom-back=""
        className="nodrag nopan"
        style={{
          position: "absolute",
          top: 6,
          left: 6,
          height: 24,
          padding: "0 10px",
          background: "rgba(0,0,0,0.55)",
          color: "#fff",
          border: "1px solid rgba(255,255,255,0.18)",
          borderRadius: "var(--radius-pill)",
          fontSize: 11,
          fontWeight: 500,
          cursor: "pointer",
          backdropFilter: "blur(2px)",
        }}
      >
        ← back
      </button>
      <div
        style={{
          position: "absolute",
          top: 6,
          right: 6,
          padding: "2px 8px",
          background: "rgba(0,0,0,0.55)",
          color: "#fff",
          border: "1px solid rgba(255,255,255,0.18)",
          borderRadius: "var(--radius-pill)",
          fontSize: 10,
          fontFamily: "var(--font-mono)",
        }}
      >
        frame {index} / {total - 1}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// NestedFrameSequencePreview: viewer for ``arrayed<arrayed<image>>``.
//
// Layout on disk: ``<parent>/<element>/<image>``. Each element is a
// directory of image files; the two current producers are
// ``frame-extraction[arrayed]`` (element = camera, dir = per-frame
// PNGs) and transposed image arrays (element = frame, dir = per-camera
// PNGs).  Both are the same type, so both share this viewer.
//
// Main view
// ~~~~~~~~~
//   * Up to ``NESTED_OUTER_CARDS`` outer group cards; each card is a
//     fanned stack of the group's first ``NESTED_INNER_THUMBS``
//     thumbnails + a corner badge showing the group's total image
//     count.
//   * A single line at the bottom-right reads ``共 M 组`` for the total
//     group count.
//   * Click a card → drill down into that group as a
//     ``FrameStripPreview``-style strip (sampled thumbs across the
//     group, zoom-on-click, back button).
//
// Data path
// ~~~~~~~~~
//   Single ``GET /api/handles/{id}/summary``. The server enriches
//   directory entries with immediate ``children``
//   (``handle_summary._list_dir_children``), so we get the per-group
//   image list without any extra listing round trips. Thumbnails go
//   through the node fileserver's ``/_thumb`` endpoint (same route
//   FrameStripPreview + VideoGrid use).
//
// Perf
// ~~~~
//   Main view fires at most ``NESTED_OUTER_CARDS × NESTED_INNER_THUMBS``
//   (= 9) thumbnail GETs. The drill-down fires up to ``STRIP_MAX_CARDS``
//   more. No probes, no full listings — one summary + a handful of tiny
//   image responses.
// ---------------------------------------------------------------------------

interface NestedFrameSequenceProps {
  baseUrl: string;
  handleId?: string;
}

interface NestedGroup {
  name: string;
  imageFiles: string[]; // sorted, image-only file names (may be capped)
  // True count of images in this group even when ``imageFiles`` was
  // truncated by the server's per-drill cap. Server surfaces this as
  // ``entry_count`` on the drilled ``frames/`` subdir (see
  // ``handle_summary._summarize_dir``); falls back to
  // ``imageFiles.length`` when absent (older gateway build).
  totalImageCount: number;
  // Extra path segments between the element dir and each image file.
  // Empty string for the flat ``<element>/<image>`` layout; ``frames/``
  // for the pack-convention ``<element>/frames/<image>`` layout. Always
  // ends with ``/`` when non-empty so URL composition is unconditional.
  pathPrefix: string;
}

const NESTED_OUTER_CARDS = 3;
const NESTED_INNER_THUMBS = 3;

const NESTED_MINI_W = 72;
const NESTED_MINI_H = Math.round((NESTED_MINI_W * 9) / 16); // 41
const NESTED_MINI_OVERLAP = 32;
const NESTED_MINI_THUMB_W = NESTED_MINI_W * 2;
const NESTED_MINI_THUMB_H = NESTED_MINI_H * 2;
// Keep every outer group card the width of a complete three-image stack.
// This gives the vertical list a clean edge without stretching the stack
// itself when a group contains fewer images.
const NESTED_CARD_W =
  NESTED_MINI_W +
  (NESTED_INNER_THUMBS - 1) * (NESTED_MINI_W - NESTED_MINI_OVERLAP);

const SEQUENCE_IMG_RE = /\.(png|jpe?g|webp|bmp)$/i;

/** Zero-pad-aware compare so ``frame_2`` sorts before ``frame_10``. */
function compareNameNumeric(a: string, b: string): number {
  return a.localeCompare(b, undefined, { numeric: true, sensitivity: "base" });
}

function NestedFrameSequencePreview({
  baseUrl,
  handleId,
}: NestedFrameSequenceProps) {
  const [nodeRoot, dirSub] = useMemo(() => splitProxyBase(baseUrl), [baseUrl]);
  const dirBase = baseUrl.replace(/\/$/, "");

  const [state, setState] = useState<
    | { kind: "loading" }
    | { kind: "waiting" }
    // ``totalGroupCount`` comes from the measured outer dimension when
    // available (otherwise all returned top-level dirs). ``groups`` is the
    // subset the capped summary enriched with at least one reachable image.
    // Two numbers ensure ``共 N 组`` reflects the true fan-out even when the
    // shared per-group child drill budget is exhausted.
    | { kind: "ok"; groups: NestedGroup[]; totalGroupCount: number }
    | { kind: "err"; message: string }
  >({ kind: "loading" });
  const reconnectTick = useReconnectTick();
  const retry = useRetryTick();

  useEffect(() => {
    if (!handleId) {
      setState({ kind: "waiting" });
      return;
    }
    let cancelled = false;
    setState({ kind: "loading" });
    (async () => {
      try {
        const summary = await getHandleSummary(handleId);
        if (cancelled) return;
        const entries = summary.fields.entries ?? [];
        // ``entries`` is intentionally capped by the summary endpoint, so
        // counting its directories under-reports large arrayed handles.  A
        // measured outer dimension is authoritative when available; retain
        // the directory count fallback for older gateways and scalar-ish
        // handles.
        const totalGroupCount = summary.dim_sizes?.[0]
          ?? summary.element_count
          ?? entries.filter((e) => e.is_dir).length;
        const groups: NestedGroup[] = entries
          .filter((e) => e.is_dir)
          .sort((a, b) => compareNameNumeric(a.name, b.name))
          .map((e) => {
            // arrayed<arrayed<image>> can put images either directly
            // under the element (``<element>/<image>``) or one deeper
            // inside a ``frames/`` subdir (``<element>/frames/<image>``,
            // the current frame-extraction + generic regrouping
            // convention). The server enriches both cases into
            // ``children`` / ``children[].children`` so we handle them
            // with the same walker.
            const direct = (e.children ?? []).filter(
              (c) => !c.is_dir && SEQUENCE_IMG_RE.test(c.name),
            );
            let files: string[];
            let pathPrefix: string;
            let totalImageCount: number;
            if (direct.length > 0) {
              files = direct.map((c) => c.name).sort(compareNameNumeric);
              pathPrefix = "";
              // Element-level entry_count includes non-image siblings;
              // fall back to the returned image count when it isn't set.
              totalImageCount = e.entry_count ?? files.length;
            } else {
              const framesDir = (e.children ?? []).find(
                (c) => c.is_dir && c.name === "frames",
              );
              const nested = (framesDir?.children ?? []).filter(
                (c) => !c.is_dir && SEQUENCE_IMG_RE.test(c.name),
              );
              files = nested.map((c) => c.name).sort(compareNameNumeric);
              pathPrefix = framesDir ? "frames/" : "";
              // The drilled ``frames/`` dir only contains images, so its
              // ``entry_count`` is the true frame count even when the
              // ``children`` list was capped at _FRAMES_DRILL_CAP.
              totalImageCount = framesDir?.entry_count ?? files.length;
            }
            return { name: e.name, imageFiles: files, pathPrefix, totalImageCount };
          })
          .filter((g) => g.imageFiles.length > 0);
        setState({ kind: "ok", groups, totalGroupCount });
      } catch (e) {
        if (cancelled) return;
        setState({ kind: "err", message: (e as Error).message });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [handleId, reconnectTick, retry.tick]);

  const [detailGroup, setDetailGroup] = useState<string | null>(null);

  if (state.kind === "loading" || state.kind === "waiting") {
    return (
      <div style={PREVIEW_SHELL}>
        <Status text={state.kind === "waiting" ? "waiting for frames…" : "reading grouped frames…"} kind="loading" />
      </div>
    );
  }
  if (state.kind === "err") {
    return (
      <div style={PREVIEW_SHELL}>
        <Status text={`summary failed: ${state.message}`} kind="error" />
        <div style={{ textAlign: "center", marginTop: 4 }}>
          <RetryLink onRetry={retry.bump} />
        </div>
      </div>
    );
  }
  if (state.groups.length === 0) {
    return (
      <div style={PREVIEW_SHELL}>
        <Status text="no groups with images" kind="info" />
      </div>
    );
  }

  const activeGroup =
    detailGroup !== null
      ? (state.groups.find((g) => g.name === detailGroup) ?? null)
      : null;

  if (activeGroup) {
    return (
      <NestedGroupDetail
        group={activeGroup}
        nodeRoot={nodeRoot}
        dirSub={dirSub}
        dirBase={dirBase}
        onBack={() => setDetailGroup(null)}
      />
    );
  }

  // The summary has a shared child-listing budget.  Its last enriched group
  // can therefore contain only a prefix of its images while still carrying a
  // larger ``totalImageCount``. Prefer cards with enough sampled filenames
  // for a complete three-thumb stack; this makes the overview useful without
  // pretending a partial server listing is a short group.  Fall back when
  // every available group is genuinely small or partially listed.
  const groupsWithCompleteThumbs = state.groups.filter(
    (g) => g.imageFiles.length >= Math.min(g.totalImageCount, NESTED_INNER_THUMBS),
  );
  const cardCandidates = groupsWithCompleteThumbs.length >= NESTED_OUTER_CARDS
    ? groupsWithCompleteThumbs
    : state.groups;
  const visibleGroups = cardCandidates.slice(0, NESTED_OUTER_CARDS);
  const hiddenGroups = Math.max(
    0,
    state.totalGroupCount - visibleGroups.length,
  );
  return (
    <div
      data-hl-nested-strip=""
      data-hl-group-count={state.totalGroupCount}
      style={{
        ...PREVIEW_SHELL,
        display: "flex",
        flexDirection: "column",
        gap: 6,
        position: "relative",
        overflow: "hidden",
      }}
    >
      <div
        style={{
          display: "flex",
          flexDirection: "column",
          gap: 10,
          alignItems: "flex-start",
        }}
      >
        {visibleGroups.map((g) => (
          <NestedGroupCard
            key={g.name}
            group={g}
            nodeRoot={nodeRoot}
            dirSub={dirSub}
            onClick={() => setDetailGroup(g.name)}
          />
        ))}
      </div>
      <div
        style={{
          display: "flex",
          justifyContent: "flex-end",
          alignItems: "center",
          gap: 8,
          fontSize: 11,
          color: "var(--inverse-muted)",
          fontFamily: "var(--font-mono)",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {hiddenGroups > 0 && (
          <span style={{ opacity: 0.7 }}>+{hiddenGroups} 隐藏</span>
        )}
        <span data-hl-group-count-label="">共 {state.totalGroupCount} 组</span>
      </div>
    </div>
  );
}

function NestedGroupCard({
  group,
  nodeRoot,
  dirSub,
  onClick,
}: {
  group: NestedGroup;
  nodeRoot: string;
  dirSub: string;
  onClick: () => void;
}) {
  const thumbs = group.imageFiles.slice(0, NESTED_INNER_THUMBS);
  const hasPartialListing = group.imageFiles.length < group.totalImageCount;
  return (
    <button
      type="button"
      onClick={onClick}
      title={`${group.name} · ${group.totalImageCount} images${hasPartialListing ? ` (${group.imageFiles.length} listed)` : ""} (click to expand)`}
      data-hl-group-card={group.name}
      className="nodrag nopan"
      style={{
        display: "flex",
        flexDirection: "column",
        width: NESTED_CARD_W,
        gap: 4,
        padding: 0,
        background: "transparent",
        border: "none",
        cursor: "zoom-in",
        color: "inherit",
      }}
    >
      <div
        style={{
          position: "relative",
          width: NESTED_CARD_W,
          height: NESTED_MINI_H,
        }}
      >
        {thumbs.map((imgName, i) => (
          <div
            key={imgName}
            style={{
              position: "absolute",
              left: i * (NESTED_MINI_W - NESTED_MINI_OVERLAP),
              top: 0,
              width: NESTED_MINI_W,
              height: NESTED_MINI_H,
              background: "#000",
              border: "1px solid rgba(255,255,255,0.18)",
              borderRadius: "var(--radius-sm)",
              overflow: "hidden",
              zIndex: i + 1,
              boxShadow: "0 1px 2px rgba(0,0,0,0.35)",
            }}
          >
            <QualityImage
              thumbnail={LazyThumb}
              source={`${nodeRoot}/${dirSub}/${encodeURIComponent(group.name)}/${group.pathPrefix}${encodeURIComponent(imgName)}`}
              className="hl-image-background"
              // Depends on the fileserver's still-image branch in
              // ``_thumb_response`` (dropping ``-ss`` for jpg/png/…):
              // before that landed a JPEG tile 500'd here. If a future
              // roll-back breaks that assumption, this URL 500s and
              // the tile paints empty — coupling point is intentional.
              src={`${nodeRoot}/_thumb/${NESTED_MINI_THUMB_W}x${NESTED_MINI_THUMB_H}/${dirSub}/${encodeURIComponent(group.name)}/${group.pathPrefix}${encodeURIComponent(imgName)}?at=0`}
              alt={imgName}
              style={{
                display: "block",
                width: "100%",
                height: "100%",
                objectFit: "cover",
                pointerEvents: "none",
              }}
            />
          </div>
        ))}
        <div
          data-hl-group-badge=""
          style={{
            position: "absolute",
            top: 2,
            right: 2,
            padding: "1px 5px",
            background: "rgba(0,0,0,0.7)",
            color: "#fff",
            fontSize: 10,
            fontFamily: "var(--font-mono)",
            fontWeight: 600,
            borderRadius: "var(--radius-pill)",
            zIndex: thumbs.length + 1,
            pointerEvents: "none",
            letterSpacing: "0.02em",
          }}
        >
          {hasPartialListing ? `${group.imageFiles.length}/${group.totalImageCount}` : group.totalImageCount}
        </div>
      </div>
      <div
        style={{
          fontSize: 10,
          color: "var(--inverse-muted)",
          fontFamily: "var(--font-mono)",
          fontVariantNumeric: "tabular-nums",
          textAlign: "left",
          maxWidth: NESTED_CARD_W,
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
        }}
      >
        {group.name}
      </div>
    </button>
  );
}

function NestedGroupDetail({
  group,
  nodeRoot,
  dirSub,
  dirBase,
  onBack,
}: {
  group: NestedGroup;
  nodeRoot: string;
  dirSub: string;
  dirBase: string;
  onBack: () => void;
}) {
  const sampledIndices = sampleIndices(group.imageFiles.length, STRIP_MAX_CARDS);
  const sampled = sampledIndices.map((i) => group.imageFiles[i]);
  const hiddenCount = Math.max(0, group.imageFiles.length - sampled.length);
  const stripWidth =
    sampled.length === 0
      ? 0
      : STRIP_TILE_W + (sampled.length - 1) * (STRIP_TILE_W - STRIP_OVERLAP);
  const [zoomIdx, setZoomIdx] = useState<number | null>(null);
  useEffect(() => {
    if (zoomIdx === null) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setZoomIdx(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [zoomIdx]);
  const zoomedName = zoomIdx !== null ? group.imageFiles[zoomIdx] : null;
  return (
    <div
      data-hl-group-detail={group.name}
      style={{
        ...PREVIEW_SHELL,
        display: "flex",
        flexDirection: "column",
        gap: 6,
        position: "relative",
        overflow: "hidden",
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
        <button
          type="button"
          onClick={onBack}
          className="nodrag nopan"
          data-tooltip="返回分组" aria-label="返回分组" aria-description="back to groups"
          data-hl-group-back=""
          style={{
            padding: "2px 8px",
            background: "transparent",
            color: "var(--inverse-muted)",
            border: "1px solid rgba(255,255,255,0.24)",
            borderRadius: "var(--radius-pill)",
            fontSize: 10,
            fontFamily: "var(--font-sans)",
            cursor: "pointer",
            lineHeight: 1,
          }}
        >
          ← 返回组
        </button>
        <span
          style={{
            fontSize: 11,
            color: "var(--text-on-dark)",
            fontFamily: "var(--font-mono)",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {group.name}
        </span>
      </div>
      <div
        style={{
          position: "relative",
          height: STRIP_TILE_H + 4,
          width: "100%",
          overflow: "hidden",
        }}
      >
        <div
          style={{
            position: "relative",
            width: stripWidth,
            height: STRIP_TILE_H,
            maxWidth: "100%",
          }}
        >
          {sampled.map((imgName, i) => {
            const isLast = i === sampled.length - 1;
            const imgIdx = sampledIndices[i];
            return (
              <button
                type="button"
                key={imgName}
                onClick={() => setZoomIdx(imgIdx)}
                data-hl-frame-card={imgIdx}
                title={`${imgName} (${imgIdx + 1} of ${group.imageFiles.length})`}
                className="nodrag nopan"
                style={{
                  position: "absolute",
                  left: i * (STRIP_TILE_W - STRIP_OVERLAP),
                  top: 0,
                  width: STRIP_TILE_W,
                  height: STRIP_TILE_H,
                  padding: 0,
                  background: "#000",
                  border: "1px solid rgba(255,255,255,0.18)",
                  borderRadius: "var(--radius-sm)",
                  overflow: "hidden",
                  cursor: "zoom-in",
                  zIndex: i + 1,
                  boxShadow: "0 1px 3px rgba(0,0,0,0.35)",
                }}
              >
                <QualityImage
                  thumbnail={LazyThumb}
                  source={`${dirBase}/${encodeURIComponent(group.name)}/${group.pathPrefix}${encodeURIComponent(imgName)}`}
                  className="hl-image-background"
                  // Same fileserver still-image-branch dependency as the
                  // outer card thumb above — keep the two call sites in
                  // sync if the URL scheme moves.
                  src={`${nodeRoot}/_thumb/${STRIP_THUMB_W}x${STRIP_THUMB_H}/${dirSub}/${encodeURIComponent(group.name)}/${group.pathPrefix}${encodeURIComponent(imgName)}?at=0`}
                  alt={imgName}
                  style={{
                    display: "block",
                    width: "100%",
                    height: "100%",
                    objectFit: "cover",
                    pointerEvents: "none",
                  }}
                />
                {isLast && hiddenCount > 0 && (
                  <div
                    style={{
                      position: "absolute",
                      inset: 0,
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "center",
                      background: "rgba(0,0,0,0.55)",
                      color: "#fff",
                      fontSize: 12,
                      fontWeight: 600,
                      fontFamily: "var(--font-mono)",
                      letterSpacing: "0.02em",
                      pointerEvents: "none",
                    }}
                  >
                    +{hiddenCount}
                  </div>
                )}
              </button>
            );
          })}
        </div>
      </div>
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: 8,
          fontSize: 11,
          color: "var(--inverse-muted)",
          fontFamily: "var(--font-mono)",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        <span>{group.imageFiles.length} images</span>
      </div>
      {zoomIdx !== null && zoomedName && (
        <FrameZoomOverlay
          url={`${dirBase}/${encodeURIComponent(group.name)}/${group.pathPrefix}${encodeURIComponent(zoomedName)}`}
          index={zoomIdx}
          total={group.imageFiles.length}
          onClose={() => setZoomIdx(null)}
        />
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Colmap3DPreview — 3D COLMAP viewer for ``colmap-*`` dir handles.
//
// Rendered as ``<iframe src="/colmaputil/index.html?embed=1">`` pointing
// at the vendored ColmapUtil build under ``public/colmaputil/``. Data flow:
//
//   1. iframe boots, posts ``{type: 'colmap-ready'}`` to parent.
//   2. parent fetches the cameras, images, or points3D model members
//      named by ``fetchFiles`` in text or binary format from the proxy
//      base URL (already same-origin via the /proxy mount).
//   3. parent posts ``{type: 'colmap-load-files', files: [...]}``
//      substituting an empty-header scaffold for any of the three that
//      isn't in ``fetchFiles`` (ColmapUtil's loader mandates all three
//      files, but happily renders "0 of X" when one side is empty).
//
// Two producing tags use it via wrapper components:
//   * ``colmap-cams`` — SfM poses only (cameras.txt+images.txt real,
//     points empty) → all cameras, 0 points.
//   * ``colmap-points`` — triangulated points only (points3D.txt real,
//     cameras/images empty) → 0 cameras, N points as a naked cloud.
//
// See ``docs/pack-spec.md#Previews`` for the architecture rationale
// and ``vendor/HOLOLAB_VENDORED.md`` for the build
// workflow when ColmapUtil ships new features.
// ---------------------------------------------------------------------------

const COLMAP_IFRAME_HEIGHT = 260;

// Frustum image-plane thumbnails. ColmapUtil clamps its internal texture
// to ``FRUSTUM_TEXTURE_MAX_DIM = 96`` px (config.js), so anything ≥ 96 on
// the long edge is functionally equivalent once rendered — the extra
// pixels only serve to make the decoded ImageBitmap look less blocky if
// the user zooms the iframe. 256 keeps per-frame payload around
// ~200 KB total (~10 KB × 21 cams at JPEG q3) without wasting bandwidth
// on pixels the frustum will discard anyway.
const FRUSTUM_THUMB_LONG_EDGE = 256;
// Cap simultaneous thumb GETs so a 21-cam frame doesn't monopolise the
// HTTP/1.1 origin's parallel-request budget while other previews on the
// same canvas are still loading. Six mirrors the browser's typical
// per-origin cap and matches ``STRIP_THUMB`` fetch batching elsewhere.
const FRUSTUM_THUMB_FETCH_CONCURRENCY = 6;

/** Parse the first ``CAMERA_ID MODEL WIDTH HEIGHT PARAMS…`` line of a
 *  COLMAP ``cameras.txt`` blob. Used to size the frustum thumbnails to the
 *  source image aspect so ``_thumb``'s letterbox pad shrinks to a hair
 *  (otherwise a square target on a 4:3 source paints black bars into the
 *  frustum plane at 96 px, which reads as UI grime).
 *
 *  All PINHOLE-undistorted frames share one camera model in practice, so
 *  the first entry is representative; return ``null`` when we can't parse
 *  and the caller falls back to a square request.
 */
function parseColmapFirstCameraDims(
  text: string,
): { width: number; height: number } | null {
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    const parts = line.split(/\s+/);
    if (parts.length < 4) return null;
    const w = Number.parseInt(parts[2], 10);
    const h = Number.parseInt(parts[3], 10);
    if (Number.isFinite(w) && Number.isFinite(h) && w > 0 && h > 0) {
      return { width: w, height: h };
    }
    return null;
  }
  return null;
}

/** Extract image NAMEs from a COLMAP ``images.txt`` blob. Format has two
 *  data lines per image: pose (``IMAGE_ID QW…TZ CAMERA_ID NAME``) then
 *  ``POINTS2D[]``. Skip comment/blank lines; NAME is the last token on
 *  every even-index data line (0, 2, 4…). NAMEs never contain whitespace
 *  in COLMAP outputs, so last-token is safe.
 */
function parseColmapImageNames(text: string): string[] {
  const names: string[] = [];
  let dataIdx = 0;
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    if ((dataIdx & 1) === 0) {
      const parts = line.split(/\s+/);
      const name = parts[parts.length - 1];
      if (name) names.push(name);
    }
    dataIdx++;
  }
  return names;
}

/** Bounded-parallel map. Preserves input order in the output. Rejects on
 *  the first worker error so an ``AbortController`` cancel unwinds cleanly.
 */
async function mapWithConcurrency<T, R>(
  items: readonly T[],
  limit: number,
  fn: (item: T, idx: number) => Promise<R>,
): Promise<R[]> {
  const results: R[] = new Array(items.length);
  let cursor = 0;
  async function worker() {
    while (cursor < items.length) {
      const idx = cursor++;
      results[idx] = await fn(items[idx], idx);
    }
  }
  const workers = Array.from(
    { length: Math.min(limit, items.length) },
    worker,
  );
  await Promise.all(workers);
  return results;
}

/** Fetch per-camera thumbnails through the node's ``_thumb`` endpoint and
 *  return a Blob per NAME (``null`` for entries that 404 or fail — the
 *  frustum for that camera stays untextured in ColmapUtil, matching the
 *  behaviour when the image was never sent). ``imagesBaseUrl`` is a
 *  ``/proxy/{node}/…/images`` URL rooted at the same origin as the .txt
 *  fetches; we split off the ``/_thumb/`` sibling and hand ffmpeg a path
 *  that follows the ``images/`` symlink to the undistort output.
 */
async function fetchFrustumThumbnails(
  imagesBaseUrl: string,
  names: readonly string[],
  thumbDims: { width: number; height: number },
  signal: AbortSignal,
  cache?: RequestCache,
): Promise<Array<{ name: string; blob: Blob } | null>> {
  const [nodeRoot, imagesSub] = splitProxyBase(imagesBaseUrl);
  const dims = `${thumbDims.width}x${thumbDims.height}`;
  return mapWithConcurrency(names, FRUSTUM_THUMB_FETCH_CONCURRENCY, async (name) => {
    // ``_thumb`` accepts PNG/JPEG stills at any depth under the workspace
    // root, follows the ``images/`` symlink, and caches per (path,mtime,
    // dims,at). Path-segment-encode the NAME so ``+`` / spaces survive.
    const encoded = name
      .split("/")
      .map((seg) => encodeURIComponent(seg))
      .join("/");
    const url = `${nodeRoot}/_thumb/${dims}/${imagesSub}/${encoded}?at=0`;
    try {
      // Thumb blobs are inherently disposable: a failed camera stays
      // un-textured in ColmapUtil (see docstring). Keep the retry
      // budget short so a page refresh with a transient server hiccup
      // doesn't stall for 30 s per missing camera before rendering.
      const r = await resilientFetch(
        url,
        { signal, cache },
        { retries: 2, baseDelayMs: 200, maxDelayMs: 800 },
      );
      if (!r.ok) return null;
      const blob = await r.blob();
      return { name, blob };
    } catch (e) {
      if ((e as Error).name === "AbortError") throw e;
      return null;
    }
  });
}

// Empty scaffolds — model_converter --output_type TXT emits headers of
// this shape for a reconstruction with zero of the given entity. Kept
// as constants so the byte pattern is stable across preview mounts.
const COLMAP_EMPTY_CAMERAS =
  "# Camera list with one line of data per camera:\n" +
  "#   CAMERA_ID, MODEL, WIDTH, HEIGHT, PARAMS[]\n" +
  "# Number of cameras: 0\n";
const COLMAP_EMPTY_IMAGES =
  "# Image list with two lines of data per image:\n" +
  "#   IMAGE_ID, QW, QX, QY, QZ, TX, TY, TZ, CAMERA_ID, NAME\n" +
  "#   POINTS2D[] as (X, Y, POINT3D_ID)\n" +
  "# Number of images: 0, mean observations per image: 0\n";
const COLMAP_EMPTY_POINTS3D =
  "# 3D point list with one line of data per point:\n" +
  "#   POINT3D_ID, X, Y, Z, R, G, B, ERROR, TRACK[] as (IMAGE_ID, POINT2D_IDX)\n" +
  "# Number of points: 0, mean track length: 0\n";

const COLMAP_EMPTY: Record<ColmapFileStem, string> = {
  cameras: COLMAP_EMPTY_CAMERAS,
  images: COLMAP_EMPTY_IMAGES,
  points3D: COLMAP_EMPTY_POINTS3D,
};

// ---------------------------------------------------------------------------
// Content LRU. Full COLMAP payloads (three model blobs + optional per-camera
// thumbnails, ready to postMessage) keyed by request tuple. On paginator
// flips into a prefetched neighbour, Colmap3DPreview hits the map and posts
// the payload synchronously — zero network, zero re-parse — so the iframe
// swaps frame content without a loading flash.
//
// Prior iteration primed only the browser HTTP cache; that shaved TTFB
// but still forced the iframe through a full fetch + parse + texture-
// upload cycle on flip.  A parsed-and-ready payload skips all of that.
//
// Capacity budget for the arrayed<colmap> worst case: ~4.5 MB images.txt +
// ~0.9 MB points3D.txt + ~0.2 KB cameras.txt + ~300 KB thumbs ≈ 5.7 MB per
// frame. Ten entries ≈ 60 MB — well below any modern renderer's heap and
// far less than the raw-image alternative (2688×2015 PNG × 21 ≈ 100–200 MB
// per frame). Cams/points previews weigh far less so a mixed cache is fine
// under the same cap. Evict oldest on overflow so a long paginate walk
// never grows unbounded.
// ---------------------------------------------------------------------------

interface ColmapPayload {
  files: Array<{ name: string; blob: Blob }>;
}

interface ColmapPayloadReq {
  baseUrl: string;
  fetchFiles: readonly ColmapFileStem[];
  imagesBaseUrl?: string;
}

const COLMAP_PAYLOAD_CACHE_CAP = 10;
const _colmapPayloadCache = new Map<string, { promise: Promise<ColmapPayload>; refresh?: number }>();

function _payloadKey(req: ColmapPayloadReq): string {
  return `${req.baseUrl}|${req.fetchFiles.join(",")}|${req.imagesBaseUrl ?? ""}`;
}

async function _fetchColmapPayloadNetwork(
  req: ColmapPayloadReq,
  cache?: RequestCache,
): Promise<ColmapPayload> {
  const dirBase = req.baseUrl.replace(/\/$/, "");
  const fetched = new Map(await Promise.all(req.fetchFiles.map(async (stem) => {
    const optional = stem === "points3D" && req.fetchFiles.includes("images");
    return [stem, await fetchColmapModelFile(dirBase, stem, optional, cache)] as const;
  })));
  const files: Array<{ name: string; blob: Blob }> = (
    ["cameras", "images", "points3D"] as const
  ).map((stem) => fetched.get(stem) ?? {
    name: `${stem}.txt`,
    blob: new Blob([COLMAP_EMPTY[stem]], { type: "text/plain" }),
  });

  const cameras = fetched.get("cameras");
  const images = fetched.get("images");
  if (req.imagesBaseUrl && cameras && images) {
    const [camDims, names] = await Promise.all([
      cameras.name.endsWith(".bin")
        ? cameras.blob.arrayBuffer().then(firstBinaryCameraDims)
        : cameras.blob.text().then(parseColmapFirstCameraDims),
      images.name.endsWith(".bin")
        ? images.blob.arrayBuffer().then(binaryImageNames)
        : images.blob.text().then(parseColmapImageNames),
    ]);
    if (names.length > 0) {
      const long = FRUSTUM_THUMB_LONG_EDGE;
      const thumbDims = camDims
        ? camDims.width >= camDims.height
          ? { width: long, height: Math.max(1, Math.round((long * camDims.height) / camDims.width)) }
          : { width: Math.max(1, Math.round((long * camDims.width) / camDims.height)), height: long }
        : { width: long, height: long };
      // Cache promise is shared across callers so individual aborts must
      // not cancel the in-flight fetch — a prefetch racing the user's
      // click still needs to land. Feed ``fetchFrustumThumbnails`` a
      // signal that never fires.
      const neverAbort = new AbortController().signal;
      const thumbs = await fetchFrustumThumbnails(
        req.imagesBaseUrl,
        names,
        thumbDims,
        neverAbort,
        cache,
      );
      for (const t of thumbs) if (t) files.push(t);
    }
  }
  return { files };
}

/** Return the payload for ``req``, hitting the LRU cache on repeat calls
 *  or in-flight prefetches. On failure the entry is evicted so the next
 *  attempt retries; success stays cached until LRU-evicted at
 *  ``COLMAP_PAYLOAD_CACHE_CAP``.
 *
 *  ``signal`` only surfaces caller-side abort at await time; the
 *  underlying fetch is not cancelled (see comment above on shared
 *  promises).  Callers await the returned promise and observe an
 *  AbortError if they've unmounted mid-flight, letting the fetch
 *  complete into the cache regardless — so a prefetch that races the
 *  user click still populates for the next flip.
 */
function loadColmapPayload(
  req: ColmapPayloadReq,
  signal?: AbortSignal,
  refresh?: number,
): Promise<ColmapPayload> {
  const key = _payloadKey(req);
  let entry = _colmapPayloadCache.get(key);
  if (entry && (!refresh || entry.refresh === refresh)) {
    // LRU refresh: re-inserting moves the key to the Map iteration end so
    // eviction targets genuinely-cold entries.
    _colmapPayloadCache.delete(key);
    _colmapPayloadCache.set(key, entry);
  } else {
    const created = _fetchColmapPayloadNetwork(req, refresh ? "reload" : undefined).catch((e) => {
      // Drop a poisoned entry so the next paginate attempt refetches.
      if (_colmapPayloadCache.get(key)?.promise === created) _colmapPayloadCache.delete(key);
      throw e;
    });
    entry = { promise: created, refresh };
    _colmapPayloadCache.delete(key);
    _colmapPayloadCache.set(key, entry);
    while (_colmapPayloadCache.size > COLMAP_PAYLOAD_CACHE_CAP) {
      const oldest = _colmapPayloadCache.keys().next().value as string | undefined;
      if (oldest === undefined || oldest === key) break;
      _colmapPayloadCache.delete(oldest);
    }
  }
  if (signal) {
    return entry.promise.then((v) => {
      if (signal.aborted) throw new DOMException("aborted", "AbortError");
      return v;
    });
  }
  return entry.promise;
}

interface Colmap3DPreviewProps {
  baseUrl: string;
  refreshToken?: number;
  // Subset of {cameras, images, points3D} the caller wants
  // fetched from ``baseUrl``. The remainder is substituted with the
  // empty-header scaffold so ColmapUtil's loader still gets all three.
  fetchFiles: readonly ColmapFileStem[];
  title: string;
  // Optional ``/proxy/{node}/…/images`` URL. When set (and cameras+images
  // are among ``fetchFiles``) we side-load JPEG thumbnails of every NAME
  // in the image model so ColmapUtil's ``makeFolderImageResolver`` picks them
  // up and textures the frustum image planes. Without it, frustums render
  // as empty wireframes (the wireframe-only mode used by cams/points
  // previews where no per-image raster is available).
  imagesBaseUrl?: string;
}

function Colmap3DPreview({
  baseUrl,
  fetchFiles,
  title,
  imagesBaseUrl,
  refreshToken,
}: Colmap3DPreviewProps) {
  const {
    trackpadNavigation,
    viewer_view,
    viewer_view_loaded,
    viewer_view_managed,
    setViewerDefault,
  } = useCanvasContext();
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const connectViewerBus = useViewerBusFrame(iframeRef);
  const [error, setError] = useState<string | null>(null);
  const reconnectTick = useReconnectTick();
  const retry = useRetryTick();
  // ``handshaken`` is monotonic — the iframe stays mounted across
  // paginator flips (see ArrayedPaginator: no per-page key on the scalar
  // wrapper), so ColmapUtil boots once and posts ``colmap-ready`` exactly
  // once. Subsequent baseUrl changes hot-swap via postMessage without
  // remount. Once true it stays true; used only to gate the initial data
  // send (waiting for the receiver to exist) and to hide the boot overlay.
  const [handshaken, setHandshaken] = useState(false);
  const [cameraReady, setCameraReady] = useState(false);
  const sentWorkflowDefaultRef = useRef(false);
  const { wrapperRef: interactionRef, activated, activate } = useViewerInteraction();
  // Deferred loading indicator for data swaps *after* the boot handshake.
  // Set true only if a payload fetch takes >500 ms; cache-hit swaps are
  // < 20 ms and even brief network fetches (~200-400 ms) usually finish
  // before the timer fires, so this never renders for the typical
  // paginate walk. Higher-than-200 ms threshold matches the user's
  // request that even brief cache misses shouldn't flash a chip.
  const [swapLoading, setSwapLoading] = useState(false);

  // Push canvas-zoom → iframe render resolution (debounced 200 ms).
  const zoom = useStore((s) => s.transform[2]);
  const zoomRef = useRef(zoom);
  zoomRef.current = zoom;
  useEffect(() => {
    const timer = setTimeout(() => {
      const cw = iframeRef.current?.contentWindow;
      if (!cw) return;
      cw.postMessage({ type: "set-render-scale", scale: zoomRef.current }, "*");
    }, 200);
    return () => clearTimeout(timer);
  }, [zoom, handshaken]);

  // Effect A — handshake listener, mounted once. ``colmap-ready`` is
  // broadcast by ColmapUtil's EmbedDataListener at iframe boot; since the
  // iframe is now stable across paginator flips (no per-page remount),
  // this listener fires exactly once and ``handshaken`` becomes
  // monotonically true.
  useEffect(() => {
    function onMessage(e: MessageEvent) {
      const iframe = iframeRef.current;
      if (!iframe || e.source !== iframe.contentWindow) return;
      const d = e.data as { type?: string; view?: unknown; viewer_id?: string } | null;
      if (d?.type === "colmap-ready") {
        setHandshaken(true);
        iframe.contentWindow?.postMessage({ type: "set-render-scale", scale: zoomRef.current }, location.origin);
      }
      if (d?.type === "hololab-viewer-ready" && d.viewer_id === "colmap") setCameraReady(true);
      if (d?.type === "hololab-viewer-camera-default") {
        setViewerDefault?.(d.view && typeof d.view === "object" ? d.view as Record<string, unknown> : null);
      }
    }
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, []);

  useEffect(() => {
    if (!viewer_view_loaded) sentWorkflowDefaultRef.current = false;
  }, [viewer_view_loaded]);

  useEffect(() => {
    if (!cameraReady || !viewer_view_loaded || sentWorkflowDefaultRef.current) return;
    sentWorkflowDefaultRef.current = true;
    iframeRef.current?.contentWindow?.postMessage(
      {
        type: "hololab-viewer-camera",
        view: viewer_view ?? WORKFLOW_FACTORY_VIEW,
        factory_view: WORKFLOW_FACTORY_VIEW,
        has_default: viewer_view != null,
        managed: viewer_view_managed,
      },
      window.location.origin,
    );
  }, [cameraReady, viewer_view_loaded, viewer_view_managed, viewer_view]);

  // Effect B — post the payload whenever the request tuple changes (and
  // the iframe is ready to receive). Cache-hit swaps resolve within a
  // microtask, and even a brief cache miss usually completes well under
  // the 500 ms indicator threshold — so the flip is perceptually silent
  // unless a genuinely slow fetch (network hiccup, big shard behind the
  // prefetch window) drags on.  Cache misses that DO cross the threshold
  // degrade to a subtle corner chip without unmounting the iframe.
  const fetchKey = fetchFiles.join(",");
  useEffect(() => {
    if (!handshaken) return;
    setError(null);
    const ctl = new AbortController();
    const showT = window.setTimeout(() => setSwapLoading(true), 500);
    (async () => {
      try {
        const payload = await loadColmapPayload(
          { baseUrl, fetchFiles, imagesBaseUrl },
          ctl.signal,
          refreshToken,
        );
        if (ctl.signal.aborted) return;
        const target = iframeRef.current?.contentWindow;
        if (!target) return;
        target.postMessage(
          { type: "colmap-load-files", files: payload.files, name: "sfm" },
          "*",
        );
      } catch (e) {
        if ((e as Error).name === "AbortError") return;
        setError((e as Error).message);
      } finally {
        window.clearTimeout(showT);
        setSwapLoading(false);
      }
    })();
    return () => {
      ctl.abort();
      window.clearTimeout(showT);
    };
  }, [baseUrl, fetchKey, imagesBaseUrl, handshaken, refreshToken, reconnectTick, retry.tick]);

  // If the iframe's own boot fetch (``/colmaputil/index.html`` +
  // chunks) died during a gateway restart it never posts
  // ``colmap-ready`` — the overlay is then permanently stuck on
  // "loading viewer…". On a true reconnect (or the user's retry click),
  // force the iframe to reload so ColmapUtil re-fetches its bundle and
  // re-hands the handshake.
  useEffect(() => {
    if (handshaken) return;
    const iframe = iframeRef.current;
    if (!iframe) return;
    // Skip the first paint (reconnectTick=0 & tick=0) — that's the
    // normal boot, not a recovery attempt.
    if (reconnectTick === 0 && retry.tick === 0) return;
    // Reassigning ``src`` re-triggers the load, even for the same URL.
    // ``sandbox`` stays as-is; only the network fetch needs replaying.
    const src = iframe.src;
    iframe.src = "about:blank";
    // Rebind on the next tick so the browser sees a real navigation.
    const t = window.setTimeout(() => {
      if (iframeRef.current) iframeRef.current.src = src;
    }, 0);
    return () => window.clearTimeout(t);
  }, [reconnectTick, retry.tick, handshaken]);

  return (
    <div ref={interactionRef} className={activated && trackpadNavigation ? "nowheel" : undefined} data-viewer-interaction={activated ? "active" : "inactive"} data-wheel-owner={activated ? "local" : undefined} style={{ position: "relative" }}>
      <iframe
        ref={iframeRef}
        onLoad={connectViewerBus}
        // ``?embed=1`` hides ColmapUtil's InitiationPage / sidebar /
        // footer, leaving only the 3D visualizer. It also arms the
        // EmbedDataListener which broadcasts ``colmap-ready`` on
        // mount so we know when it's safe to postMessage.
        src={versionedViewerUrl("/colmaputil/index.html?embed=1")}
        title={title}
        // allow-scripts: viewer needs JS. allow-same-origin: served
        // from same origin (vite proxy in dev, SPA mount in prod) so
        // its own asset chunks resolve without a cross-origin dance.
        sandbox="allow-scripts allow-same-origin"
        style={{
          width: "100%",
          height: COLMAP_IFRAME_HEIGHT,
          boxSizing: "border-box",
          ...viewerInteractionStyle(activated),
          borderRadius: "var(--radius-sm)",
          background: "#000",
          display: "block",
        }}
      />
      {(!handshaken || error) && (
        <div
          style={{
            position: "absolute",
            inset: 0,
            display: "flex",
            flexDirection: "column",
            alignItems: "center",
            justifyContent: "center",
            gap: 4,
            background: "rgba(0,0,0,0.55)",
            color: error ? "var(--status-failed)" : "var(--text-on-dark)",
            fontSize: 11,
            // The text stays click-through so it doesn't steal wheel /
            // drag events from the viewer beneath; the retry chip below
            // opts back in.
            pointerEvents: "none",
            padding: "0 var(--space-2)",
            textAlign: "center",
          }}
        >
          <div>{error ? `load failed — ${error}` : "loading viewer…"}</div>
          {error && (
            <div style={{ pointerEvents: "auto" }}>
              <RetryLink onRetry={retry.bump} />
            </div>
          )}
        </div>
      )}
      {/* Post-boot data-swap indicator — a tiny corner chip so a cache
          miss doesn't hide the previous frame like the full boot overlay
          does. Cache hits leave ``swapLoading`` false so nothing renders
          and the flip is silent. */}
      {handshaken && !error && swapLoading && (
        <div
          style={{
            position: "absolute",
            top: 6,
            right: 6,
            zIndex: 11,
            padding: "2px 6px",
            fontSize: 10,
            borderRadius: "var(--radius-sm)",
            background: "rgba(0,0,0,0.55)",
            color: "var(--text-on-dark)",
            pointerEvents: "none",
            fontFamily: "var(--font-mono)",
          }}
        >
          loading…
        </div>
      )}
      {/* Transparent shield — blocks wheel/hover passthrough when inactive.
          Sits above the loading overlay (z:10 vs nothing) so the first
          click on a loaded viewer activates rather than firing into the iframe. */}
      {handshaken && !error && !activated && (
        <ViewerInteractionShield activate={activate} />
      )}
    </div>
  );
}

const COLMAP_CAMS_FETCH = ["cameras", "images"] as const;
const COLMAP_POINTS_FETCH = ["points3D"] as const;
const COLMAP_FRAME_FETCH = ["cameras", "images", "points3D"] as const;

function ColmapCamsPreview({ baseUrl, refreshToken }: { baseUrl: string; refreshToken?: number }) {
  return (
    <Colmap3DPreview
      baseUrl={baseUrl}
      refreshToken={refreshToken}
      fetchFiles={COLMAP_CAMS_FETCH}
      title="colmap-cams viewer"
    />
  );
}

function ColmapPointsPreview({ baseUrl, refreshToken }: { baseUrl: string; refreshToken?: number }) {
  return (
    <Colmap3DPreview
      baseUrl={baseUrl}
      refreshToken={refreshToken}
      fetchFiles={COLMAP_POINTS_FETCH}
      title="colmap-points viewer"
    />
  );
}

function ColmapFramePreview({ baseUrl, refreshToken }: { baseUrl: string; refreshToken?: number }) {
  // triangulate @0.3.0 / @0.4.0 store the COLMAP model under sparse/0/
  // inside each frame element directory — adjust the base before the
  // standard triple-fetch. Naming kept as ``ColmapFramePreview`` for
  // historical parity even though @0.4.0 emits the ``colmap`` tag.
  const trimmed = baseUrl.replace(/\/$/, "");
  const sparseBase = `${trimmed}/sparse/0`;
  // ``images/`` inside the frame element is a symlink into the
  // image-undistort output — the node fileserver follows it at serve time,
  // and ``_thumb`` accepts PNG stills so ffmpeg produces a compressed
  // JPEG per camera at request time (see ``fetchFrustumThumbnails``).
  const imagesBase = `${trimmed}/images`;
  return (
    <Colmap3DPreview
      baseUrl={sparseBase}
      refreshToken={refreshToken}
      fetchFiles={COLMAP_FRAME_FETCH}
      title="colmap frame viewer"
      imagesBaseUrl={imagesBase}
    />
  );
}

// ---------------------------------------------------------------------------
// Rig previews — thin wrappers over Colmap3DPreview for outputs shaped by
// the rig calibration / triangulation packs.
// ---------------------------------------------------------------------------

// rig-calibration puts its COLMAP model at ``sparse_phase2_txt/`` after
// the phase-2 bundle_adjuster + model_converter. Adjust the base URL
// once and hand the standard triple-fetch to Colmap3DPreview.
function RigExtrinsicsPreview({ baseUrl, refreshToken }: { baseUrl: string; refreshToken?: number }) {
  const sparseBase = `${baseUrl.replace(/\/$/, "")}/sparse_phase2_txt`;
  return (
    <Colmap3DPreview
      baseUrl={sparseBase}
      refreshToken={refreshToken}
      fetchFiles={COLMAP_FRAME_FETCH}
      title="rig-calibration viewer"
    />
  );
}

// rig-group-triangulation ships ``groups_manifest.json`` listing every
// group + its ``work/group_NNNN/text/`` COLMAP model. A group is only
// meaningful together with its timestamp/point count so the pager row
// shows both; ``failed`` groups from the manifest are dropped since they
// have no model to render.
interface RigGroupMeta {
  index: number;
  t_center_ns?: number;
  registered_images?: number;
  points3D?: number;
}
interface RigGroupsManifest {
  groups?: RigGroupMeta[];
  failed?: number[];
}

function RigPoints4dPreview({ baseUrl, refreshToken }: { baseUrl: string; refreshToken?: number }) {
  const [state, setState] = useState<
    | { kind: "loading" }
    | { kind: "ok"; groups: RigGroupMeta[] }
    | { kind: "err"; message: string }
  >({ kind: "loading" });
  const [idx, setIdx] = useState(0);
  const wrapperRef = useRef<HTMLDivElement>(null);
  const [hovered, setHovered] = useState(false);
  const reconnectTick = useReconnectTick();
  const retry = useRetryTick();

  useEffect(() => {
    const ctl = new AbortController();
    setState({ kind: "loading" });
    setIdx(0);
    (async () => {
      try {
        const dirBase = baseUrl.replace(/\/$/, "");
        const r = await resilientFetch(`${dirBase}/groups_manifest.json`, {
          signal: ctl.signal,
          cache: refreshToken ? "reload" : undefined,
        });
        if (!r.ok) throw new Error(`groups_manifest.json: HTTP ${r.status}`);
        const parsed = (await r.json()) as RigGroupsManifest;
        const groups = (parsed.groups ?? []).filter(
          (g) => typeof g.index === "number",
        );
        if (ctl.signal.aborted) return;
        setState({ kind: "ok", groups });
      } catch (e) {
        if ((e as Error).name === "AbortError") return;
        setState({ kind: "err", message: (e as Error).message });
      }
    })();
    return () => ctl.abort();
  }, [baseUrl, refreshToken, reconnectTick, retry.tick]);

  const total = state.kind === "ok" ? state.groups.length : 0;
  const move = useCallback(
    (delta: number) => {
      if (total <= 0) return;
      setIdx((prev) => (prev + delta + total) % total);
    },
    [total],
  );

  useEffect(() => {
    if (!hovered) return;
    function onKey(e: KeyboardEvent) {
      if (e.key === "ArrowLeft") {
        move(-1);
        e.preventDefault();
      } else if (e.key === "ArrowRight") {
        move(1);
        e.preventDefault();
      }
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [hovered, move]);

  if (state.kind === "loading") {
    return (
      <div style={PREVIEW_SHELL}>
        <Status text="reading groups_manifest.json…" kind="loading" />
      </div>
    );
  }
  if (state.kind === "err") {
    return (
      <div style={PREVIEW_SHELL}>
        <Status text={`groups load failed: ${state.message}`} kind="error" />
        <div style={{ textAlign: "center", marginTop: 4 }}>
          <RetryLink onRetry={retry.bump} />
        </div>
      </div>
    );
  }
  if (state.groups.length === 0) {
    return (
      <div style={PREVIEW_SHELL}>
        <Status text="no groups" kind="info" />
      </div>
    );
  }

  const safeIdx = Math.min(idx, state.groups.length - 1);
  const group = state.groups[safeIdx];
  const groupTag = `group_${String(group.index).padStart(4, "0")}`;
  const groupBase = `${baseUrl.replace(/\/$/, "")}/work/${groupTag}/text`;
  const points = group.points3D ?? 0;
  const cams = group.registered_images ?? 0;
  const detail = `${cams} cams · ${points} pts`;

  return (
    <div
      ref={wrapperRef}
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
    >
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          gap: 8,
          padding: "0 0 var(--space-1) 0",
          fontSize: 11,
          color: "var(--inverse-muted)",
          fontFamily: "var(--font-mono)",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        <button data-tooltip="上一组"
          type="button"
          onClick={() => move(-1)}
          className="nodrag nopan"
          style={{
            background: "transparent",
            border: "1px solid var(--border-strong)",
            color: "var(--text-on-dark)",
            padding: "1px 6px",
            borderRadius: "var(--radius-sm)",
            cursor: "pointer",
            fontFamily: "inherit",
          }}
          aria-label="previous group"
        >
          ‹
        </button>
        <span>
          {groupTag} ({safeIdx + 1}/{state.groups.length}) · {detail}
        </span>
        <button data-tooltip="下一组"
          type="button"
          onClick={() => move(1)}
          className="nodrag nopan"
          style={{
            background: "transparent",
            border: "1px solid var(--border-strong)",
            color: "var(--text-on-dark)",
            padding: "1px 6px",
            borderRadius: "var(--radius-sm)",
            cursor: "pointer",
            fontFamily: "inherit",
          }}
          aria-label="next group"
        >
          ›
        </button>
      </div>
      <Colmap3DPreview
        baseUrl={groupBase}
        refreshToken={refreshToken}
        fetchFiles={COLMAP_FRAME_FETCH}
        title="rig-points4d viewer"
      />
    </div>
  );
}

// rig-frame-extraction@0.1.1 ships the exposure-timeline PNG/HTML pair as
// a soft second output. The preview is the static ``_full`` PNG (never
// obstructive, always renders inside the node card); the interactive
// plotly HTML is one click away via the corner link — new tab so the
// canvas doesn't get scrolled/refreshed.
function RigTimelinePreview({ baseUrl }: { baseUrl: string }) {
  const dir = baseUrl.replace(/\/$/, "");
  const pngUrl = `${dir}/exposure_timeline_full.png`;
  const htmlUrl = `${dir}/exposure_timeline_zoom.html`;
  return (
    <div style={{ ...PREVIEW_SHELL, position: "relative" }}>
      <QualityImage
        className="hl-image-background"
        source={pngUrl}
        src={mediaVariant(pngUrl, "_thumb", "480x320", "at=0&unpadded=true")}
        alt="exposure timeline (full public overlap window)"
        style={{
          display: "block",
          margin: "0 auto",
          maxWidth: "100%",
          maxHeight: 260,
          borderRadius: "var(--radius-sm)",
        }}
      />
      <a
        href={htmlUrl}
        target="_blank"
        rel="noreferrer noopener"
        className="nodrag nopan"
        data-tooltip="打开交互时间线" aria-label="打开交互时间线"
        style={{
          position: "absolute",
          top: 6,
          right: 8,
          background: "rgba(0,0,0,0.55)",
          color: "var(--text-on-dark)",
          textDecoration: "none",
          fontSize: 10,
          fontFamily: "var(--font-mono)",
          padding: "2px 6px",
          borderRadius: "var(--radius-sm)",
          border: "1px solid var(--border-strong)",
        }}
      >
        interactive ↗
      </a>
    </div>
  );
}

// ---------------------------------------------------------------------------
// ±3 neighbour prefetch helpers.
//
// When the user turns a page in ArrayedPaginator, the scalar viewer must
// have its data on hand before it can render.  Idle-time prefetch on the
// ±3 neighbours means a common paginate walk always finds its next
// destination already parsed in ``_colmapPayloadCache`` — the flip posts
// synchronously and no loading indicator fires.
// ---------------------------------------------------------------------------

// Prefetchers are content-level — they populate the in-memory
// ``_colmapPayloadCache`` with a full postMessage-ready payload
// (model blobs + thumbnails) so a paginator flip into a
// prefetched neighbour resolves synchronously without any network or
// re-parse round-trip. Composed URLs must match exactly what the
// wrapper components (``ColmapFramePreview`` / ``ColmapPointsPreview``)
// hand to ``Colmap3DPreview`` — otherwise cache keys diverge and the
// flip pays a cold-fetch penalty.
// The handle summary caps directory entries. Discover the rest through
// the file proxy when a flat COLMAP frame array exceeds that limit.
async function listColmapFrames(baseUrl: string): Promise<string[]> {
  const [nodeRoot, base] = splitProxyBase(baseUrl);
  const query = new URLSearchParams({ base, pattern: "*/sparse/0/cameras.*" });
  const response = await resilientFetch(`${nodeRoot}/_glob?${query}`);
  if (!response.ok) return [];
  const { files } = (await response.json()) as { files: string[] };
  return files.flatMap((file) => {
    const match = /^([^/.][^/]*)\/sparse\/0\/cameras\.(?:txt|bin)$/.exec(file);
    return match ? [match[1]] : [];
  });
}

function prefetchColmapFrame(elementUrl: string): void {
  const trimmed = elementUrl.replace(/\/$/, "");
  void loadColmapPayload({
    baseUrl: `${trimmed}/sparse/0`,
    fetchFiles: COLMAP_FRAME_FETCH,
    imagesBaseUrl: `${trimmed}/images`,
  }).catch(() => {});
}

function prefetchColmapPoints(elementUrl: string): void {
  void loadColmapPayload({
    baseUrl: elementUrl.replace(/\/$/, ""),
    fetchFiles: COLMAP_POINTS_FETCH,
  }).catch(() => {});
}

// Prefetch scheduling. ``requestIdleCallback`` was the original policy —
// wait until the tab is idle so the ±3 warmup doesn't compete with the
// current frame's render. In practice this made rapid paginate walks
// suffer: the tab is never idle while the user is clicking, so idle
// callbacks queue up and the cache never gets ahead. A tiny fixed
// timeout fires just after the render tick (browser has finished paint)
// and reliably wins the race against the next click, so a user
// hammering Next never outpaces the prefetch beyond a single page.
function scheduleIdle(fn: () => void): number {
  return window.setTimeout(fn, 50);
}

function cancelIdle(id: number): void {
  clearTimeout(id);
}

// ---------------------------------------------------------------------------
// ArrayedPaginator — top pager row + scalar viewer of the selected element.
//
// The default frontend policy is "predefine a scalar viewer for tag T; if
// no arrayed<T> viewer exists, wrap the scalar one with this paginator."
// See ``docs/pack-spec.md#Previews`` — this is the generic escape hatch so
// arrayed outputs are never left previewless.
//
// Data flow
// ~~~~~~~~~
//   * Single ``GET /api/handles/{id}/summary`` gives the top-level entries;
//     each ``is_dir`` entry is one array element. Sorted zero-pad-aware
//     (``frame_9`` < ``frame_10``) so the pager order matches on-disk.
//   * The selected element's ``baseUrl`` is composed as ``<baseUrl>/<name>``;
//     the scalar viewer sees exactly the URL it would see for a scalar
//     handle pointing at that subdir.
//
// UI
// ~~
//   * ‹ prev · current name (i / N) · next ›  — tokens + double-theme
//     compliant. Compact enough to sit above a 260-px iframe without
//     eating vertical room.
//   * ArrowLeft / ArrowRight while hovered advance the pager.
//   * Mounting a fresh scalar with a new baseUrl re-runs its data effect,
//     which is fine — the iframe stays put and just receives new files.
// ---------------------------------------------------------------------------

interface ArrayedPaginatorProps {
  baseUrl: string;
  handleId?: string;
  renderScalar: (elementBaseUrl: string, elementHandleId?: string) => React.ReactNode;
  // Partial mode — provided by the drawer while a fan-out is still in
  // progress. When set, the paginator skips the aggregate-handle
  // summary fetch entirely and pages through the given done shards.
  // Each element carries its own ``proxy_url`` (the shard's output
  // handle URL, which is exactly ``<parent_ws>/<port>/<element_id>/``
  // — the URL the scalar viewer expects). ``expectedTotal`` drives
  // the ``i / total`` pager text so operators see "3 / 100" instead
  // of "3 / 3" while shards trickle in.
  partial?: PartialArrayedInfo;
  // Called idle-time for the ±3 element URLs around the current page so
  // the browser HTTP cache is warm before the user flips to that page.
  // Pass a viewer-specific function (``prefetchColmapFrame`` etc); omit
  // for viewers whose data can't be trivially pre-fetched.  Not called
  // in partial mode (shard URLs may not be stable yet).
  prefetchElement?: (elementUrl: string) => void;
  listMoreElements?: (baseUrl: string) => Promise<string[]>;
  // Per-dimension labels (outer→inner). Length ≥ 2 promotes the
  // paginator into nested mode: an inner ArrayedPaginator wraps the
  // caller's scalar viewer and pages through the selected outer
  // element's sub-elements. Length 0/1 keeps the flat single-level
  // behaviour. Server-enriched ``children`` in the top summary carry
  // the inner names one level deep, so nested mode composes the inner
  // element URL without a second network round trip.
  dimLabels?: string[];
  // Breadcrumb parents fed by the outer paginator when this instance
  // is the inner level. Rendered ahead of this level's pager label so
  // the operator sees the full path ``frame_0000 / camera_0000`` at
  // the top instead of just the leaf. Empty at the outermost level.
  breadcrumb?: string[];
  // Pre-computed element list — populated by the outer paginator's
  // sub-element walk (from the summary's ``children`` field). Skips
  // the inner fetch, since summary-of-a-subdir isn't a separate REST
  // endpoint. Absent at the outermost level → normal summary fetch.
  elementsOverride?: string[];
}

function ArrayedPaginator({
  baseUrl,
  handleId,
  renderScalar,
  partial,
  dimLabels,
  breadcrumb,
  elementsOverride,
  prefetchElement,
  listMoreElements,
}: ArrayedPaginatorProps) {
  // Track children *by outer element name* so nested-mode inner
  // paginator receives the correct list per selection. Populated only
  // when depth ≥ 2 at the outer level; empty otherwise.
  const [state, setState] = useState<
    | { kind: "loading" }
    | { kind: "waiting" }
    | {
        kind: "ok";
        elements: string[];
        elementUrls?: string[];
        elementHandleIds?: string[];
        expectedTotal?: number;
        innerByElement?: Record<string, string[]>;
      }
    | { kind: "err"; message: string }
  >({ kind: "loading" });
  const [idx, setIdx] = useState(0);
  const wrapperRef = useRef<HTMLDivElement>(null);
  const prefetchIdleRef = useRef<number | null>(null);
  const [hovered, setHovered] = useState(false);
  const nested = (dimLabels?.length ?? 0) >= 2;
  const reconnectTick = useReconnectTick();
  const retry = useRetryTick();

  useEffect(() => {
    // Element list handed in by an outer paginator — skip the fetch
    // entirely, we're the inner level of a nested paginator.
    if (elementsOverride) {
      setState({ kind: "ok", elements: elementsOverride });
      setIdx((prev) => (prev >= elementsOverride.length ? 0 : prev));
      return;
    }
    // Partial mode short-circuits the summary fetch — the drawer has
    // already resolved per-shard handles, so we render directly from
    // the caller-provided element list.
    if (partial) {
      setState({
        kind: "ok",
        elements: partial.elements.map((e) => e.element_id),
        elementUrls: partial.elements.map((e) => e.proxy_url),
        elementHandleIds: partial.elements.map((e) => e.handle_id ?? ""),
        expectedTotal: partial.expectedTotal,
      });
      setIdx((prev) =>
        prev >= partial.elements.length ? 0 : prev,
      );
      return;
    }
    if (!handleId) {
      setState({ kind: "waiting" });
      return;
    }
    let cancelled = false;
    setState({ kind: "loading" });
    setIdx(0);
    (async () => {
      try {
        const summary = await getHandleSummary(handleId);
        if (cancelled) return;
        const entries = summary.fields.entries ?? [];
        const elementDirs = entries
          .filter((e) => e.is_dir && !e.name.startsWith("."))
          .sort((a, b) => compareNameNumeric(a.name, b.name));
        let names = elementDirs.map((e) => e.name);
        if (!nested && listMoreElements && summary.fields.truncated) {
          const more = await listMoreElements(baseUrl).catch(() => []);
          if (cancelled) return;
          names = [...new Set([...names, ...more])].sort(compareNameNumeric);
        }
        // Depth ≥ 2: precompute inner element lists from the summary's
        // enriched ``children`` (server already drilled one level).
        // Depth 1 leaves innerByElement undefined so nothing changes
        // for the vast majority of arrayed handles.
        let innerByElement: Record<string, string[]> | undefined;
        if (nested) {
          innerByElement = {};
          for (const e of elementDirs) {
            const kids = (e.children ?? [])
              .filter((c) => c.is_dir && !c.name.startsWith("."))
              .sort((a, b) => compareNameNumeric(a.name, b.name));
            innerByElement[e.name] = kids.map((k) => k.name);
          }
        }
        setState({ kind: "ok", elements: names, innerByElement });
      } catch (e) {
        if (cancelled) return;
        setState({ kind: "err", message: (e as Error).message });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [handleId, partial, elementsOverride, nested, reconnectTick, retry.tick, listMoreElements, baseUrl]);

  const total = state.kind === "ok" ? state.elements.length : 0;
  const move = useCallback(
    (delta: number) => {
      if (total <= 0) return;
      setIdx((prev) => (prev + delta + total) % total);
    },
    [total],
  );

  useEffect(() => {
    if (!hovered) return;
    function onKey(e: KeyboardEvent) {
      if (e.key === "ArrowLeft") {
        move(-1);
        e.preventDefault();
      } else if (e.key === "ArrowRight") {
        move(1);
        e.preventDefault();
      }
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [hovered, move]);

  // Idle-time ±3 prefetch.  Reschedule on every page change so the window
  // always tracks the current index.  Skipped in partial mode (shard URLs
  // are ephemeral) and when no prefetch callback is wired.
  useEffect(() => {
    if (!prefetchElement || state.kind !== "ok" || partial || state.elements.length <= 1) return;
    const elements = state.elements;
    const elementUrls = (state as { elementUrls?: string[] }).elementUrls;
    const total = elements.length;
    const cur = Math.min(idx, total - 1);
    const dBase = baseUrl.replace(/\/$/, "");

    if (prefetchIdleRef.current !== null) cancelIdle(prefetchIdleRef.current);
    prefetchIdleRef.current = scheduleIdle(() => {
      for (let d = -3; d <= 3; d++) {
        if (d === 0) continue;
        const ni = (cur + d + total) % total;
        const nUrl = elementUrls?.[ni] ?? `${dBase}/${encodePathSegments(elements[ni])}`;
        prefetchElement(nUrl);
      }
      prefetchIdleRef.current = null;
    });
    return () => {
      if (prefetchIdleRef.current !== null) {
        cancelIdle(prefetchIdleRef.current);
        prefetchIdleRef.current = null;
      }
    };
  }, [idx, state, prefetchElement, partial, baseUrl]);

  if (state.kind === "loading" || state.kind === "waiting") {
    return (
      <div style={PREVIEW_SHELL}>
        <Status text={state.kind === "waiting" ? "waiting for elements…" : "reading elements…"} kind="loading" />
      </div>
    );
  }
  if (state.kind === "err") {
    return (
      <div style={PREVIEW_SHELL}>
        <Status text={`summary failed: ${state.message}`} kind="error" />
        <div style={{ textAlign: "center", marginTop: 4 }}>
          <RetryLink onRetry={retry.bump} />
        </div>
      </div>
    );
  }
  if (state.elements.length === 0) {
    return (
      <div style={PREVIEW_SHELL}>
        <Status text="no elements" kind="info" />
      </div>
    );
  }

  const safeIdx = Math.min(idx, state.elements.length - 1);
  const currentName = state.elements[safeIdx];
  const dirBase = baseUrl.replace(/\/$/, "");
  // Partial mode carries per-element proxy URLs; scalar mode composes
  // the element URL from the aggregate handle's baseUrl + element name.
  const elementUrl =
    state.elementUrls?.[safeIdx] ??
    `${dirBase}/${encodePathSegments(currentName)}`;
  const isSingle = state.elements.length === 1;
  // Pager total shows expected count (parent's expected_shards) in
  // partial mode, and the known element count in normal mode.
  const totalDisplay = state.expectedTotal ?? state.elements.length;
  const isPartial = state.expectedTotal !== undefined;
  // Dim label for this level — used to prefix the pager label ("frame:")
  // and to make the wrapping div carry the label as a data attr for
  // bundle inspection / e2e hooks. First entry of ``dimLabels`` since
  // outer→inner.
  const thisDimLabel = dimLabels && dimLabels.length > 0 ? dimLabels[0] : "";
  const breadcrumbParts = [...(breadcrumb ?? [])];
  if (nested) {
    // At the outer level of a 2-D paginator, keep the outer name in
    // the breadcrumb passed down to the inner paginator so its label
    // shows the full path.
    breadcrumbParts.push(currentName);
  }

  return (
    <div
      ref={wrapperRef}
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
      data-hl-arrayed-paginator=""
      data-hl-arrayed-count={state.elements.length}
      data-hl-arrayed-partial={isPartial ? "" : undefined}
      data-hl-arrayed-expected={state.expectedTotal ?? undefined}
      data-hl-arrayed-dim-label={thisDimLabel || undefined}
      data-hl-arrayed-depth={nested ? 2 : 1}
      data-hl-arrayed-breadcrumb={(breadcrumb ?? []).join(" / ") || undefined}
      style={{
        ...PREVIEW_SHELL,
        display: "flex",
        flexDirection: "column",
        gap: 6,
      }}
    >
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 8,
          fontSize: 11,
          fontFamily: "var(--font-mono)",
          fontVariantNumeric: "tabular-nums",
          color: "var(--text-on-dark)",
        }}
      >
        <button data-tooltip="上一项"
          type="button"
          onClick={() => move(-1)}
          disabled={isSingle}
          aria-label="previous element"
          className="nodrag nopan"
          style={pagerBtnStyle(isSingle)}
        >
          ‹
        </button>
        <div
          title={currentName}
          data-hl-arrayed-current={currentName}
          style={{
            flex: 1,
            minWidth: 0,
            display: "flex",
            justifyContent: "center",
            alignItems: "baseline",
            gap: 8,
            whiteSpace: "nowrap",
            overflow: "hidden",
            textOverflow: "ellipsis",
          }}
        >
          <span
            style={{
              overflow: "hidden",
              textOverflow: "ellipsis",
              minWidth: 0,
            }}
          >
            {currentName}
          </span>
          <span style={{ color: "var(--inverse-muted)" }}>
            {safeIdx + 1} / {totalDisplay}
            {isPartial && (
              <span
                title="fanout in progress — showing completed shards only"
                style={{ marginLeft: 6, opacity: 0.85 }}
              >
                (partial)
              </span>
            )}
          </span>
        </div>
        <button data-tooltip="下一项"
          type="button"
          onClick={() => move(1)}
          disabled={isSingle}
          aria-label="next element"
          className="nodrag nopan"
          style={pagerBtnStyle(isSingle)}
        >
          ›
        </button>
      </div>
      {/* Breadcrumb — shown only when we're the inner level of a
          nested paginator; leading crumbs give the outer path. */}
      {(breadcrumb ?? []).length > 0 && (
        <div
          data-hl-arrayed-breadcrumb-row=""
          style={{
            fontSize: 10,
            fontFamily: "var(--font-mono)",
            color: "var(--inverse-muted)",
            display: "flex",
            gap: 4,
            alignItems: "center",
            flexWrap: "wrap",
          }}
        >
          {(breadcrumb ?? []).map((crumb, i, arr) => (
            <Fragment key={`${i}-${crumb}`}>
              <span>{crumb}</span>
              {i < arr.length - 1 && <span style={{ opacity: 0.5 }}>/</span>}
            </Fragment>
          ))}
        </div>
      )}
      {/* No per-element key — the scalar viewer stays mounted across
          selection changes so heavyweight children (Colmap3DPreview's
          iframe, WebGL context, etc.) don't reboot on every flip.
          Wrappers absorb the new ``baseUrl`` prop and hot-swap their
          content via their own useEffect; stale-fetch races are the
          child's responsibility, and Colmap3DPreview handles them via
          AbortController + shared cache-promise semantics. In nested
          mode the same rule applies — the inner ArrayedPaginator sees
          new ``elementsOverride`` and refreshes its own state without a
          remount. */}
      <div>
        {nested ? (
          <ArrayedPaginator
            baseUrl={elementUrl}
            renderScalar={renderScalar}
            elementsOverride={state.innerByElement?.[currentName] ?? []}
            dimLabels={dimLabels?.slice(1)}
            breadcrumb={breadcrumbParts}
          />
        ) : (
          renderScalar(elementUrl, state.elementHandleIds?.[safeIdx])
        )}
      </div>
    </div>
  );
}

function pagerBtnStyle(disabled: boolean): React.CSSProperties {
  return {
    appearance: "none",
    border: "1px solid var(--border-strong)",
    background: "transparent",
    color: disabled ? "var(--inverse-muted)" : "var(--text-on-dark)",
    borderRadius: "var(--radius-sm)",
    width: 22,
    height: 20,
    lineHeight: "18px",
    padding: 0,
    fontFamily: "inherit",
    fontSize: 13,
    cursor: disabled ? "default" : "pointer",
    opacity: disabled ? 0.4 : 1,
  };
}
