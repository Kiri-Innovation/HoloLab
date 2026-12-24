import { useEffect, useRef, useState } from 'react';
import { useCanvasContext } from './CanvasContext';
import { useViewerInteraction, ViewerInteractionShield } from './ViewerInteraction';
import { useViewerBusFrame } from './ViewerBus';
import { versionedViewerUrl } from './viewerBuild';
import type { WorkflowViewerView } from '../api';
import {
  buildColmap4dBoundsView,
  buildColmap4dCameraMessage,
  parseViewerCameraDefaultEvent,
} from './colmap4dCameraView';
import {
  DEFAULT_MAX_TRACKS,
  loadColmap4dMetadata,
  loadColmap4dPayload,
  loadColmap4dTracks,
  parseColmap4dTimeMeta,
  streamColmap4dPoints,
  type Colmap4dTracksMode,
} from './colmap4dPayload';
import {
  colmap4dThumbUrl,
  extractTimedImages,
  selectThumbnailTargets,
  type TimedImageItem,
  type TimeWindowState,
} from './colmap4dThumbs';

type StageState = 'idle' | 'loading' | 'loaded' | 'error';

interface PointsStatus {
  state: StageState;
  shown: number;
  total: number;
  targetShown?: number;
  mode?: Colmap4dTracksMode;
  error?: string;
}

interface TracksStatus {
  state: StageState;
  mode: Colmap4dTracksMode;
  error?: string;
}

interface ThumbsStatus {
  state: StageState;
  loaded: number;
  windowTotal: number;
  windowDone: number;
  totalImages: number;
  error?: string;
}

const THUMB_CONCURRENCY = 4;
const THUMB_FLUSH_BATCH = 8;
const THUMB_FLUSH_MS = 200;
const CONSECUTIVE_404_CUTOFF = 8;
const COLMAPUTIL_TOOLBAR_HEIGHT_PX = 34;

export function Colmap4DPreview({baseUrl, imagesUrl, camsOnly = false, refreshToken = 0, onMissingTables}: {
  baseUrl: string; imagesUrl: string; camsOnly?: boolean; refreshToken?: number; onMissingTables?: () => Promise<boolean>;
}) {
  const {
    viewer_view,
    viewer_view_loaded,
    viewer_view_managed,
    setViewerDefault,
  } = useCanvasContext();
  const {wrapperRef, activated, activate} = useViewerInteraction();
  const frame = useRef<HTMLIFrameElement>(null);
  const [handshaken, setHandshaken] = useState(false);
  const [cameraReady, setCameraReady] = useState(false);
  const connectViewerBus = useViewerBusFrame(frame, 0);
  const [loadedCameras, setLoadedCameras] = useState<{baseUrl: string; boundsView: WorkflowViewerView | null; unposed: boolean} | null>(null);
  const camerasReady = loadedCameras?.baseUrl === baseUrl;
  const [fatalError, setFatalError] = useState<string | null>(null);
  const [retry, setRetry] = useState(0);
  const [points, setPoints] = useState<PointsStatus>({state: 'idle', shown: 0, total: 0});
  const [tracksStatus, setTracksStatus] = useState<TracksStatus>({state: 'idle', mode: 'sampled'});
  const [thumbs, setThumbs] = useState<ThumbsStatus>({
    state: 'idle', loaded: 0, windowTotal: 0, windowDone: 0, totalImages: 0,
  });

  const sentWorkflowDefaultRef = useRef(false);
  const setViewerDefaultRef = useRef(setViewerDefault);
  setViewerDefaultRef.current = setViewerDefault;
  const onMissingTablesRef = useRef(onMissingTables);
  onMissingTablesRef.current = onMissingTables;
  const pendingMessages = useRef<Array<Record<string, unknown>>>([]);
  const handshakenRef = useRef(false);
  const onTimeWindowRef = useRef<(win: TimeWindowState) => void>(() => {});
  const onRequestImageRef = useRef<(name: string) => void>(() => {});
  const onRequestTracksRef = useRef<(req: {mode: Colmap4dTracksMode; maxTracks?: number}) => void>(() => {});
  const activateRef = useRef(activate);
  activateRef.current = activate;
  const retryPointsRef = useRef<() => void>(() => {});
  const retryThumbsRef = useRef<() => void>(() => {});

  const postToViewer = (message: Record<string, unknown>) => {
    const target = frame.current?.contentWindow;
    if (handshakenRef.current && target) {
      target.postMessage(message, location.origin);
    } else {
      pendingMessages.current.push(message);
    }
  };

  useEffect(() => {
    const receive = (event: MessageEvent) => {
      if (event.source !== frame.current?.contentWindow || event.origin !== location.origin) return;
      const data = event.data as Record<string, unknown> | null;
      if (!data || typeof data !== 'object') return;
      if (data.type === 'hololab-viewer-ready') {
        setCameraReady(true);
        return;
      }
      if (data.type === 'hololab-viewer-camera-default') {
        setViewerDefaultRef.current?.(parseViewerCameraDefaultEvent(data.view));
        return;
      }
      if (data.type === 'colmap-time-window') {
        const hasTime = Boolean(data.hasTime);
        const minNs = Number(data.minNs);
        const maxNs = Number(data.maxNs);
        const currentNs = Number(data.currentNs);
        const sigmaNs = Number(data.sigmaNs);
        if (Number.isFinite(minNs) && Number.isFinite(maxNs) && Number.isFinite(currentNs) && Number.isFinite(sigmaNs)) {
          onTimeWindowRef.current({hasTime, minNs, maxNs, currentNs, sigmaNs});
        }
        return;
      }
      if (data.type === 'colmap-request-image') {
        const name = typeof data.name === 'string' ? data.name : '';
        if (name) onRequestImageRef.current(name);
        return;
      }
      if (data.type === 'colmap-request-tracks') {
        const mode: Colmap4dTracksMode = data.mode === 'all' ? 'all' : 'sampled';
        const rawMax = Number(data.maxTracks);
        const maxTracks = Number.isSafeInteger(rawMax) && rawMax > 0 ? rawMax : DEFAULT_MAX_TRACKS;
        onRequestTracksRef.current({mode, maxTracks});
        return;
      }
      if (data.type === 'colmap-view-mode') {
        if (data.mode === 'spacetime') activateRef.current();
        return;
      }
      if (data.type === 'colmap-ready') {
        handshakenRef.current = true;
        setHandshaken(true);
        const target = frame.current?.contentWindow;
        if (target && pendingMessages.current.length > 0) {
          const queued = pendingMessages.current;
          pendingMessages.current = [];
          for (const msg of queued) target.postMessage(msg, location.origin);
        }
      }
    };
    window.addEventListener('message', receive);
    return () => window.removeEventListener('message', receive);
  }, []);

  useEffect(() => {
    if (!viewer_view_loaded) sentWorkflowDefaultRef.current = false;
  }, [viewer_view_loaded]);

  useEffect(() => {
    sentWorkflowDefaultRef.current = false;
  }, [baseUrl]);

  // Apply the workflow's saved default view (or per-artifact camera bounds when
  // unset) once per artifact/workflow load, after both the iframe camera and
  // the workflow-view lookup are ready. Never overwrite later interactive orbits.
  useEffect(() => {
    const target = frame.current?.contentWindow;
    if (
      !target ||
      !cameraReady ||
      !camerasReady ||
      loadedCameras?.unposed ||
      !viewer_view_loaded ||
      sentWorkflowDefaultRef.current
    ) {
      return;
    }
    sentWorkflowDefaultRef.current = true;
    target.postMessage(
      buildColmap4dCameraMessage({
        viewerView: viewer_view,
        viewerViewManaged: viewer_view_managed,
        boundsView: loadedCameras?.boundsView ?? null,
      }),
      location.origin,
    );
  }, [cameraReady, camerasReady, loadedCameras, viewer_view_loaded, viewer_view_managed, viewer_view, baseUrl]);

  useEffect(() => {
    const abort = new AbortController();
    let alive = true;
    const cache = refreshToken ? 'reload' : undefined;

    pendingMessages.current = [];
    setLoadedCameras(null);
    setFatalError(null);
    setPoints({state: camsOnly ? 'loaded' : 'idle', shown: 0, total: 0});
    setTracksStatus({state: 'idle', mode: 'sampled'});
    setThumbs({state: camsOnly ? 'loaded' : 'idle', loaded: 0, windowTotal: 0, windowDone: 0, totalImages: 0});

    // Thumbnail progressive scheduler state (scoped to this baseUrl/imagesUrl lifecycle).
    let timedItems: TimedImageItem[] = [];
    let currentWindow: TimeWindowState | null = null;
    const loadedThumbs = new Set<string>();
    const skippedThumbs = new Set<string>();
    const inFlightThumbs = new Set<string>();
    let activeThumbWorkers = 0;
    let consecutive404 = 0;
    let thumbsHaltedForMissingDir = false;
    let thumbError: string | undefined;
    let pendingThumbBatch: Array<{name: string; blob: Blob}> = [];
    let flushTimer: number | null = null;
    let pointsAbort: AbortController | null = null;
    let tracksAbort: AbortController | null = null;
    let tracksSampledLoaded = false;
    let tracksAllLoaded = false;
    let pointsAllLoaded = false;
    let tracksInFlightMode: Colmap4dTracksMode | null = null;
    let modelTracksCount = 0;

    const flushThumbs = () => {
      if (flushTimer !== null) {
        window.clearTimeout(flushTimer);
        flushTimer = null;
      }
      if (!alive || pendingThumbBatch.length === 0) return;
      const batch = pendingThumbBatch;
      pendingThumbBatch = [];
      postToViewer({type: 'colmap-append-images', files: batch});
    };

    const scheduleFlush = () => {
      if (pendingThumbBatch.length >= THUMB_FLUSH_BATCH) {
        flushThumbs();
      } else if (flushTimer === null) {
        flushTimer = window.setTimeout(flushThumbs, THUMB_FLUSH_MS);
      }
    };

    const updateThumbsUi = (windowTotal: number, windowDone: number) => {
      if (!alive) return;
      const busy = windowDone < windowTotal && !thumbsHaltedForMissingDir && !thumbError;
      setThumbs({
        state: thumbError ? 'error' : busy ? 'loading' : 'loaded',
        loaded: loadedThumbs.size,
        windowTotal,
        windowDone,
        totalImages: timedItems.length,
        error: thumbError,
      });
    };

    const fetchOnDemandThumb = (name: string) => {
      if (!alive || abort.signal.aborted || !imagesUrl || !name) return;
      if (loadedThumbs.has(name) || inFlightThumbs.has(name)) return;
      inFlightThumbs.add(name);
      void (async () => {
        try {
          const url = colmap4dThumbUrl(imagesUrl, name);
          const response = await fetch(url, {signal: abort.signal, cache});
          if (!alive || abort.signal.aborted) return;
          if (response.ok) {
            const blob = await response.blob();
            if (!alive || abort.signal.aborted) return;
            loadedThumbs.add(name);
            postToViewer({type: 'colmap-append-images', files: [{name: `images/${name}`, blob}]});
          } else {
            skippedThumbs.add(name);
          }
        } catch {
          // Best-effort on-demand image request
        } finally {
          inFlightThumbs.delete(name);
        }
      })();
    };

    onRequestImageRef.current = fetchOnDemandThumb;

    const fetchOnDemandTracks = ({mode, maxTracks}: {mode: Colmap4dTracksMode; maxTracks?: number}) => {
      if (!alive || abort.signal.aborted || modelTracksCount <= 0) {
        return;
      }
      if (mode === 'sampled' && tracksSampledLoaded) return;
      if (mode === 'all' && tracksAllLoaded && pointsAllLoaded) return;
      if (tracksInFlightMode === mode) return;

      tracksAbort?.abort();
      const ctl = new AbortController();
      tracksAbort = ctl;
      const onParentAbort = () => ctl.abort();
      abort.signal.addEventListener('abort', onParentAbort, {once: true});
      tracksInFlightMode = mode;
      setTracksStatus({state: 'loading', mode});

      const tracksReq =
        mode === 'all' && tracksAllLoaded
          ? Promise.resolve(null)
          : loadColmap4dTracks(baseUrl, ctl.signal, cache, {
              mode,
              maxTracks: mode === 'sampled' ? (maxTracks ?? DEFAULT_MAX_TRACKS) : undefined,
              raw: true,
            });

      // In 'all' mode, also stream ALL points matching ALL tracks so displayed points and tracks
      // remain 1-to-1 consistent (never leaving full tracks with only 1,000 tracks' points).
      const pointsAllReq =
        mode === 'all' && !camsOnly && !pointsAllLoaded
          ? (() => {
              setPoints(prev => ({...prev, state: 'loading', mode: 'all', shown: 0}));
              return streamColmap4dPoints(baseUrl, {
                signal: ctl.signal,
                cache,
                tracksMode: 'all',
                chunk: 100_000,
                onChunk: (chunk) => {
                  if (!alive || ctl.signal.aborted) return;
                  if (chunk.chunkShown > 0 || chunk.chunkIndex === 0 || chunk.done) {
                    postToViewer({
                      type: 'colmap-append-points',
                      files: chunk.files,
                      reset: chunk.chunkIndex === 0,
                      target: 'all',
                      done: chunk.done,
                      totalPoints: chunk.total,
                      shownPoints: chunk.shown,
                    });
                  }
                  setPoints({
                    state: chunk.done ? 'loaded' : 'loading',
                    shown: chunk.shown,
                    total: chunk.total,
                    targetShown: chunk.targetShown,
                    mode: 'all',
                  });
                },
              });
            })()
          : Promise.resolve(null);

      void Promise.all([tracksReq, pointsAllReq])
        .then(([res, ptsRes]) => {
          if (!alive || ctl.signal.aborted) return;
          if (mode === 'all') {
            tracksAllLoaded = true;
            if (ptsRes !== null || camsOnly) pointsAllLoaded = true;
          } else {
            tracksSampledLoaded = true;
            if (res && !res.sampled) tracksAllLoaded = true;
          }
          setTracksStatus({state: 'loaded', mode});
          if (res) {
            postToViewer({
              type: 'colmap-append-tracks',
              mode,
              files: res.files,
              meta: {
                mode: res.mode,
                maxTracks: res.maxTracks,
                totalTracks: res.totalTracks,
                shownTracks: res.shownTracks,
                selectedTracks: res.selectedTracks,
                segmentRunCount: res.segmentRunCount,
                totalVertices: res.totalVertices,
                shownVertices: res.shownVertices,
                gapThresholdNs: res.gapThresholdNs,
                brokenGapCount: res.brokenGapCount,
                sampled: res.sampled,
              },
            });
          }
        })
        .catch((e) => {
          ctl.abort();
          if (!alive || abort.signal.aborted) return;
          const message = (e as Error)?.message || (mode === 'all' ? '全量轨迹/点云加载失败' : '轨迹加载失败');
          setTracksStatus({state: 'error', mode, error: message});
          if (mode === 'all') {
            setPoints(prev => (prev.mode === 'all' ? {...prev, state: 'loaded', mode: 'sampled'} : prev));
          }
          postToViewer({type: 'colmap-tracks-error', mode, error: message});
        })
        .finally(() => {
          abort.signal.removeEventListener('abort', onParentAbort);
          if (tracksAbort === ctl) {
            tracksAbort = null;
            tracksInFlightMode = null;
          }
        });
    };

    onRequestTracksRef.current = fetchOnDemandTracks;

    const pumpThumbs = () => {
      if (!alive || abort.signal.aborted || camsOnly || !imagesUrl || timedItems.length === 0 || thumbsHaltedForMissingDir) {
        return;
      }
      const plan = selectThumbnailTargets(timedItems, loadedThumbs, skippedThumbs, inFlightThumbs, currentWindow);
      updateThumbsUi(plan.inWindowTotal, plan.inWindowDone);

      let cursor = 0;
      while (activeThumbWorkers < THUMB_CONCURRENCY && cursor < plan.queue.length) {
        const name = plan.queue[cursor++];
        if (inFlightThumbs.has(name) || loadedThumbs.has(name) || skippedThumbs.has(name)) continue;
        inFlightThumbs.add(name);
        activeThumbWorkers++;

        void (async () => {
          try {
            const url = colmap4dThumbUrl(imagesUrl, name);
            const response = await fetch(url, {signal: abort.signal, cache});
            if (!alive || abort.signal.aborted) return;
            if (response.ok) {
              const blob = await response.blob();
              if (!alive || abort.signal.aborted) return;
              consecutive404 = 0;
              loadedThumbs.add(name);
              pendingThumbBatch.push({name: `images/${name}`, blob});
              scheduleFlush();
            } else if (response.status === 404) {
              skippedThumbs.add(name);
              if (loadedThumbs.size === 0) {
                consecutive404++;
                if (consecutive404 >= CONSECUTIVE_404_CUTOFF) {
                  thumbsHaltedForMissingDir = true;
                }
              }
            } else {
              skippedThumbs.add(name);
              const detail = await response.json().then(d => d.detail).catch(() => '');
              thumbError = `HTTP ${response.status}${detail ? `: ${detail}` : ''}`;
            }
          } catch (e) {
            if ((e as Error).name === 'AbortError') return;
            skippedThumbs.add(name);
            thumbError = (e as Error).message || '缩略图请求失败';
          } finally {
            inFlightThumbs.delete(name);
            activeThumbWorkers--;
            if (alive && !abort.signal.aborted) {
              const nextPlan = selectThumbnailTargets(
                timedItems, loadedThumbs, skippedThumbs, inFlightThumbs, currentWindow,
              );
              if (activeThumbWorkers === 0) flushThumbs();
              updateThumbsUi(nextPlan.inWindowTotal, nextPlan.inWindowDone);
              if (!thumbsHaltedForMissingDir && nextPlan.queue.length > 0 && !thumbError) {
                pumpThumbs();
              }
            }
          }
        })();
      }
      if (activeThumbWorkers === 0) flushThumbs();
    };

    onTimeWindowRef.current = (win: TimeWindowState) => {
      currentWindow = win;
      pumpThumbs();
    };

    retryThumbsRef.current = () => {
      if (!alive || camsOnly) return;
      thumbError = undefined;
      thumbsHaltedForMissingDir = false;
      consecutive404 = 0;
      skippedThumbs.clear();
      pumpThumbs();
    };

    const startPointsStream = () => {
      if (!alive || abort.signal.aborted || camsOnly) return;
      pointsAbort?.abort();
      const ctl = new AbortController();
      pointsAbort = ctl;
      const onParentAbort = () => ctl.abort();
      abort.signal.addEventListener('abort', onParentAbort, {once: true});
      const useTrackFirstCap = modelTracksCount > 0;
      setPoints({state: 'loading', shown: 0, total: 0, mode: useTrackFirstCap ? 'sampled' : undefined});

      void streamColmap4dPoints(baseUrl, {
        signal: ctl.signal,
        cache,
        tracksMode: useTrackFirstCap ? 'sampled' : undefined,
        maxTracks: useTrackFirstCap ? DEFAULT_MAX_TRACKS : undefined,
        onChunk: (chunk) => {
          if (!alive || ctl.signal.aborted) return;
          if (chunk.chunkShown > 0 || chunk.chunkIndex === 0 || chunk.done) {
            postToViewer({
              type: 'colmap-append-points',
              files: chunk.files,
              reset: chunk.chunkIndex === 0,
              target: 'sampled',
              done: chunk.done,
              alreadyComplete: useTrackFirstCap && chunk.sampledTracks === false,
              totalPoints: chunk.total,
              shownPoints: chunk.shown,
            });
          }
          if (chunk.done && useTrackFirstCap && chunk.sampledTracks === false) {
            pointsAllLoaded = true;
          }
          setPoints({
            state: chunk.done ? 'loaded' : 'loading',
            shown: chunk.shown,
            total: chunk.total,
            targetShown: chunk.targetShown,
            mode: useTrackFirstCap ? 'sampled' : undefined,
          });
        },
      }).catch((e) => {
        if (!alive || ctl.signal.aborted) return;
        setPoints(prev => ({...prev, state: 'error', error: (e as Error).message || '点云加载失败'}));
      }).finally(() => {
        abort.signal.removeEventListener('abort', onParentAbort);
      });
    };

    retryPointsRef.current = startPointsStream;

    const metadataPromise = camsOnly
      ? Promise.resolve(null)
      : loadColmap4dMetadata(baseUrl, abort.signal, cache).catch(() => null);

    void Promise.all([
      loadColmap4dPayload(baseUrl, 'cameras', abort.signal, cache),
      metadataPromise,
    ])
      .then(async ([p, metadata]) => {
        if (!alive || abort.signal.aborted) return;
        const timeMeta = await parseColmap4dTimeMeta(p.files);
        if (!alive || abort.signal.aborted) return;
        modelTracksCount = typeof timeMeta?.tracks_count === 'number' ? timeMeta.tracks_count : 0;

        const isUnposed = Boolean(
          timeMeta &&
          timeMeta.has_poses === false &&
          ((Array.isArray(timeMeta.observations) && timeMeta.observations.length > 0) ||
            (Array.isArray(timeMeta.unposed_images) && timeMeta.unposed_images.length > 0)),
        );

        const boundsView = isUnposed ? null : buildColmap4dBoundsView(p.cameraBounds);
        postToViewer({type: 'colmap-load-files', files: p.files, name: 'colmap4d preview', datasetKey: baseUrl});
        setLoadedCameras({baseUrl, boundsView, unposed: isUnposed});

        if (isUnposed) {
          setPoints({state: 'loaded', shown: 0, total: 0});
          setThumbs({state: 'loaded', loaded: 0, windowTotal: 0, windowDone: 0, totalImages: 0});
          // Prefetch the initial filmstrip images so unposed frames appear immediately;
          // remaining frames load on demand via `colmap-request-image`.
          if (imagesUrl && timeMeta) {
            const obsList =
              Array.isArray(timeMeta.observations) && timeMeta.observations.length > 0
                ? timeMeta.observations
                : (timeMeta.unposed_images ?? []);
            for (const obs of obsList.slice(0, 8)) {
              fetchOnDemandThumb(obs.name);
            }
          }
          return;
        }

        if (!camsOnly) {
          if (metadata?.point_source === 'none') {
            if (metadata.dense_diagnostic) {
              retryPointsRef.current = () => setRetry(n => n + 1);
              setPoints({state: 'error', shown: 0, total: 0, error: metadata.dense_diagnostic});
            } else {
              setPoints({state: 'loaded', shown: 0, total: 0});
            }
          } else {
            // Unified spatiotemporal point-cloud streaming for both standard points3D and point_map.
            startPointsStream();
          }

          if (imagesUrl && p.imageNames.length > 0) {
            const extracted = await extractTimedImages(p.files, p.imageNames);
            if (!alive || abort.signal.aborted) return;
            timedItems = extracted.items;
            if (!currentWindow) currentWindow = extracted.initialWindow;
            pumpThumbs();
          } else {
            setThumbs({state: 'loaded', loaded: 0, windowTotal: 0, windowDone: 0, totalImages: 0});
          }
        }
      })
      .catch((e) => {
        if (!alive || (e as Error).name === 'AbortError') return;
        const msg = (e as Error).message || '相机加载失败';
        if (onMissingTablesRef.current && msg.includes('HTTP 404')) {
          void onMissingTablesRef.current().then((switched) => {
            if (!switched && alive && !abort.signal.aborted) setFatalError(msg);
          });
          return;
        }
        setFatalError(msg);
      });

    return () => {
      alive = false;
      abort.abort();
      pointsAbort?.abort();
      tracksAbort?.abort();
      onRequestImageRef.current = () => {};
      onRequestTracksRef.current = () => {};
      if (flushTimer !== null) window.clearTimeout(flushTimer);
    };
  }, [baseUrl, imagesUrl, camsOnly, refreshToken, retry]);

  const showBootOverlay = !fatalError && (!handshaken || !camerasReady);
  const hasStreamError = points.state === 'error' || thumbs.state === 'error';
  const isStreaming = !camsOnly && camerasReady && !fatalError && (
    points.state === 'loading' || thumbs.state === 'loading' || tracksStatus.state === 'loading'
  );

  const progressParts: string[] = [];
  if (points.state === 'loading') {
    const denom = points.targetShown ?? (points.mode === 'all' ? points.total : Math.min(points.total, 200_000));
    const label = points.mode === 'all' ? '全量点云' : '点云';
    progressParts.push(
      points.shown > 0
        ? `${label} ${points.shown.toLocaleString()}${denom > 0 ? ` / ${denom.toLocaleString()}` : ''}`
        : `${label}加载中…`,
    );
  }
  if (tracksStatus.state === 'loading') {
    progressParts.push(tracksStatus.mode === 'all' ? '全量轨迹加载中…' : '抽样轨迹加载中…');
  }
  if (thumbs.state === 'loading' && thumbs.windowTotal > 0) {
    progressParts.push(`缩略图 ${thumbs.windowDone} / ${thumbs.windowTotal}`);
  }

  return (
    <div
      ref={wrapperRef}
      className="nodrag nowheel"
      data-viewer-interaction={activated ? 'active' : 'inactive'}
      data-wheel-owner={activated ? 'local' : undefined}
      style={{position: 'relative', width: '100%'}}
    >
      <iframe
        ref={frame}
        onLoad={connectViewerBus}
        title="colmap4d viewer"
        src={versionedViewerUrl('/colmaputil/index.html?embed=1')}
        sandbox="allow-scripts allow-same-origin"
        style={{
          width: '100%',
          height: 420,
          border: 0,
          borderRadius: 'var(--radius-sm)',
          display: 'block',
          background: '#000',
        }}
      />
      {(showBootOverlay || fatalError) && (
        <div
          role="status"
          style={{
            position: 'absolute',
            inset: 0,
            zIndex: 12,
            display: 'flex',
            flexDirection: 'column',
            alignItems: 'center',
            justifyContent: 'center',
            gap: 6,
            background: 'rgba(0,0,0,0.58)',
            color: fatalError ? 'var(--status-failed, #fca5a5)' : 'var(--text-on-dark, #e5e7eb)',
            fontSize: 12,
            padding: '0 12px',
            textAlign: 'center',
            pointerEvents: fatalError ? 'auto' : 'none',
          }}
        >
          <div>{fatalError ? `加载失败：${fatalError}` : '正在加载相机 / 时间轴…'}</div>
          {fatalError && (
            <button
              type="button"
              onClick={() => setRetry(n => n + 1)}
              style={{
                padding: '3px 10px',
                fontSize: 11,
                borderRadius: 'var(--radius-sm, 4px)',
                border: '1px solid rgba(255,255,255,0.28)',
                background: 'rgba(255,255,255,0.12)',
                color: '#fff',
                cursor: 'pointer',
              }}
            >
              重试
            </button>
          )}
        </div>
      )}
      {camerasReady && !fatalError && (isStreaming || hasStreamError) && (
        <div
          role="status"
          data-colmap4d-status={hasStreamError ? 'error' : 'loading'}
          style={{
            position: 'absolute',
            left: 10,
            bottom: 10,
            zIndex: 11,
            display: 'flex',
            alignItems: 'center',
            gap: 8,
            padding: '4px 8px',
            borderRadius: 'var(--radius-sm, 4px)',
            background: hasStreamError ? 'rgba(127, 29, 29, 0.88)' : 'rgba(17, 24, 39, 0.72)',
            color: hasStreamError ? '#fecaca' : '#e5e7eb',
            fontSize: 11,
            fontFamily: 'var(--font-mono, monospace)',
            pointerEvents: hasStreamError ? 'auto' : 'none',
            maxWidth: 'calc(100% - 20px)',
          }}
        >
          {hasStreamError ? (
            <>
              <span>
                {points.state === 'error' ? `点云失败：${points.error}` : ''}
                {points.state === 'error' && thumbs.state === 'error' ? ' · ' : ''}
                {thumbs.state === 'error' ? `缩略图失败：${thumbs.error}` : ''}
              </span>
              {points.state === 'error' && (
                <button
                  type="button"
                  onClick={() => retryPointsRef.current()}
                  style={{
                    padding: '1px 6px',
                    fontSize: 10,
                    borderRadius: 3,
                    border: '1px solid rgba(255,255,255,0.35)',
                    background: 'rgba(255,255,255,0.14)',
                    color: '#fff',
                    cursor: 'pointer',
                  }}
                >
                  重试点云
                </button>
              )}
              {thumbs.state === 'error' && (
                <button
                  type="button"
                  onClick={() => retryThumbsRef.current()}
                  style={{
                    padding: '1px 6px',
                    fontSize: 10,
                    borderRadius: 3,
                    border: '1px solid rgba(255,255,255,0.35)',
                    background: 'rgba(255,255,255,0.14)',
                    color: '#fff',
                    cursor: 'pointer',
                  }}
                >
                  重试缩略图
                </button>
              )}
            </>
          ) : (
            <span>{progressParts.join(' · ') || '加载中…'}</span>
          )}
        </div>
      )}
      {handshaken && camerasReady && !fatalError && !activated && (
        <ViewerInteractionShield activate={activate} topOffset={COLMAPUTIL_TOOLBAR_HEIGHT_PX} />
      )}
    </div>
  );
}
