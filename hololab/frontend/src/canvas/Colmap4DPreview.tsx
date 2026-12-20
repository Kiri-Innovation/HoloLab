import { useEffect, useRef, useState } from 'react';
import { useViewerInteraction, ViewerInteractionShield } from './ViewerInteraction';
import { useViewerBusFrame } from './ViewerBus';
import { versionedViewerUrl } from './viewerBuild';
import {
  loadColmap4dFramePoints,
  loadColmap4dMetadata,
  loadColmap4dPayload,
  streamColmap4dPoints,
  type Colmap4dFramePayload,
} from './colmap4dPayload';
import {
  buildDenseTimelineIndex,
  DENSE_CACHE_MAX_BYTES,
  DENSE_CACHE_MAX_ENTRIES,
  DENSE_COARSE_MAX_POINTS,
  DENSE_FINE_MAX_POINTS,
  DENSE_FINE_SETTLE_MS,
  DenseFrameLruCache,
  prepareViewerFrameFiles,
  selectDenseFrameTarget,
  type DenseFrameTarget,
  type DenseTimelineIndex,
} from './colmap4dDenseFrames';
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

export function Colmap4DPreview({baseUrl, imagesUrl, camsOnly = false, refreshToken = 0}: {
  baseUrl: string; imagesUrl: string; camsOnly?: boolean; refreshToken?: number;
}) {
  const {wrapperRef, activated, activate} = useViewerInteraction();
  const frame = useRef<HTMLIFrameElement>(null);
  const [handshaken, setHandshaken] = useState(false);
  const connectViewerBus = useViewerBusFrame(frame, 0);
  const [camerasReady, setCamerasReady] = useState(false);
  const [fatalError, setFatalError] = useState<string | null>(null);
  const [retry, setRetry] = useState(0);
  const [points, setPoints] = useState<PointsStatus>({state: 'idle', shown: 0, total: 0});
  const [thumbs, setThumbs] = useState<ThumbsStatus>({
    state: 'idle', loaded: 0, windowTotal: 0, windowDone: 0, totalImages: 0,
  });

  const cameraView = useRef<{v: number; mode: string; yaw: number; pitch: number; fov: number; orbitTarget: number[]; orbitRadius: number}>();
  const pendingMessages = useRef<Array<Record<string, unknown>>>([]);
  const handshakenRef = useRef(false);
  const onTimeWindowRef = useRef<(win: TimeWindowState) => void>(() => {});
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
      if (data.type === 'hololab-viewer-ready' && cameraView.current) {
        frame.current?.contentWindow?.postMessage(
          {type: 'hololab-viewer-camera', managed: true, has_default: true, view: cameraView.current},
          location.origin,
        );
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
    const abort = new AbortController();
    let alive = true;
    const cache = refreshToken ? 'reload' : undefined;

    pendingMessages.current = [];
    setCamerasReady(false);
    setFatalError(null);
    setPoints({state: camsOnly ? 'loaded' : 'idle', shown: 0, total: 0});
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

    // On-demand per-frame dense point reconstruction state (ray_grid+depth_map / legacy point_map).
    let denseModeSource: 'ray_grid_depth' | 'point_map' | null = null;
    let denseIndex: DenseTimelineIndex | null = null;
    const denseCache = new DenseFrameLruCache<Colmap4dFramePayload>(
      DENSE_CACHE_MAX_ENTRIES,
      DENSE_CACHE_MAX_BYTES,
    );
    let denseAbort: AbortController | null = null;
    let prefetchAbort: AbortController | null = null;
    let fineTimer: number | null = null;
    let displayedTargetKey: string | null = null;
    let displayedTier: 'coarse' | 'fine' | null = null;
    let displayedWithinWindow: boolean | null = null;
    let displayedPayload: Colmap4dFramePayload | null = null;

    const clearDenseActivity = () => {
      if (fineTimer !== null) {
        window.clearTimeout(fineTimer);
        fineTimer = null;
      }
      denseAbort?.abort();
      denseAbort = null;
      prefetchAbort?.abort();
      prefetchAbort = null;
    };

    const postDenseFrame = (
      target: DenseFrameTarget,
      payload: Colmap4dFramePayload,
      tier: 'coarse' | 'fine',
    ) => {
      const files = prepareViewerFrameFiles(payload.files, target.withinWindow);
      postToViewer({
        type: 'colmap-append-points',
        files,
        reset: true,
        totalPoints: payload.totalPixels,
        shownPoints: payload.shown,
      });
      displayedTargetKey = target.key;
      displayedTier = tier;
      displayedWithinWindow = target.withinWindow;
      displayedPayload = payload;
      setPoints({
        state: 'loaded',
        shown: payload.shown,
        total: payload.totalPixels,
      });
    };

    const scheduleNextFramePrefetch = (target: DenseFrameTarget) => {
      if (!alive || abort.signal.aborted || !denseModeSource || !denseIndex?.hasTime) return;
      const nextIdx = target.groupIndex + 1;
      if (nextIdx >= denseIndex.groups.length) return;
      const nextGroup = denseIndex.groups[nextIdx];
      const nextBaseKey = `t:${nextGroup.tNs}:${nextGroup.imageIds.join(',')}`;
      if (denseCache.get(`${nextBaseKey}:fine`) || denseCache.get(`${nextBaseKey}:coarse`)) return;

      prefetchAbort?.abort();
      const ctl = new AbortController();
      prefetchAbort = ctl;
      const onParentAbort = () => ctl.abort();
      abort.signal.addEventListener('abort', onParentAbort, {once: true});

      void loadColmap4dFramePoints(baseUrl, {
        imageIds: nextGroup.imageIds,
        maxPoints: DENSE_COARSE_MAX_POINTS,
        source: denseModeSource,
        signal: ctl.signal,
        cache,
      })
        .then((payload) => {
          if (!alive || ctl.signal.aborted) return;
          denseCache.set(`${nextBaseKey}:coarse`, payload, payload.approxBytes);
          if (payload.stride <= 1) {
            denseCache.set(`${nextBaseKey}:fine`, payload, payload.approxBytes);
          }
        })
        .catch(() => {
          // Idle prefetch is best-effort and never overrides foreground status.
        })
        .finally(() => {
          abort.signal.removeEventListener('abort', onParentAbort);
        });
    };

    const requestDenseFrame = (win: TimeWindowState | null, forceReload = false) => {
      if (!alive || abort.signal.aborted || !denseModeSource || !denseIndex) return;
      const target = selectDenseFrameTarget(denseIndex, win);
      if (!target) {
        setPoints({state: 'loaded', shown: 0, total: 0});
        return;
      }

      if (
        !forceReload &&
        displayedTargetKey === target.key &&
        displayedTier === 'fine' &&
        displayedPayload
      ) {
        if (displayedWithinWindow !== target.withinWindow) {
          postDenseFrame(target, displayedPayload, 'fine');
        }
        return;
      }

      clearDenseActivity();

      const coarseKey = `${target.key}:coarse`;
      const fineKey = `${target.key}:fine`;
      const activeSource = denseModeSource;
      const reqCache = forceReload ? 'reload' : cache;

      const fetchTier = (tier: 'coarse' | 'fine') => {
        if (!alive || abort.signal.aborted) return;
        denseAbort?.abort();
        const ctl = new AbortController();
        denseAbort = ctl;
        const onParentAbort = () => ctl.abort();
        abort.signal.addEventListener('abort', onParentAbort, {once: true});

        const maxPoints = tier === 'fine' ? DENSE_FINE_MAX_POINTS : DENSE_COARSE_MAX_POINTS;
        void loadColmap4dFramePoints(baseUrl, {
          imageIds: target.imageIds,
          maxPoints,
          source: activeSource,
          signal: ctl.signal,
          cache: reqCache,
        })
          .then((payload) => {
            if (!alive || ctl.signal.aborted) return;
            denseCache.set(tier === 'fine' ? fineKey : coarseKey, payload, payload.approxBytes);
            if (tier === 'coarse' && payload.stride <= 1) {
              denseCache.set(fineKey, payload, payload.approxBytes);
              postDenseFrame(target, payload, 'fine');
              scheduleNextFramePrefetch(target);
              return;
            }
            postDenseFrame(target, payload, tier);
            if (tier === 'coarse') {
              fineTimer = window.setTimeout(() => {
                fineTimer = null;
                fetchTier('fine');
              }, DENSE_FINE_SETTLE_MS);
            } else {
              scheduleNextFramePrefetch(target);
            }
          })
          .catch((e) => {
            if (!alive || ctl.signal.aborted) return;
            setPoints(prev => ({
              ...prev,
              state: 'error',
              error: (e as Error).message || '帧点云加载失败',
            }));
          })
          .finally(() => {
            abort.signal.removeEventListener('abort', onParentAbort);
          });
      };

      if (!forceReload) {
        const fineCached = denseCache.get(fineKey);
        if (fineCached) {
          postDenseFrame(target, fineCached, 'fine');
          scheduleNextFramePrefetch(target);
          return;
        }
        const coarseCached = denseCache.get(coarseKey);
        if (coarseCached) {
          postDenseFrame(target, coarseCached, coarseCached.stride <= 1 ? 'fine' : 'coarse');
          if (coarseCached.stride > 1) {
            fineTimer = window.setTimeout(() => {
              fineTimer = null;
              fetchTier('fine');
            }, DENSE_FINE_SETTLE_MS);
          } else {
            scheduleNextFramePrefetch(target);
          }
          return;
        }
      }

      setPoints(prev => ({state: 'loading', shown: prev.shown, total: prev.total}));
      fetchTier('coarse');
    };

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
      if (denseModeSource) {
        requestDenseFrame(win);
      }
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
      setPoints({state: 'loading', shown: 0, total: 0});

      void streamColmap4dPoints(baseUrl, {
        signal: ctl.signal,
        cache,
        onChunk: (chunk) => {
          if (!alive || ctl.signal.aborted) return;
          if (chunk.chunkShown > 0 || chunk.chunkIndex === 0) {
            postToViewer({
              type: 'colmap-append-points',
              files: chunk.files,
              reset: chunk.chunkIndex === 0,
              totalPoints: chunk.total,
              shownPoints: chunk.shown,
            });
          }
          setPoints({
            state: chunk.done ? 'loaded' : 'loading',
            shown: chunk.shown,
            total: chunk.total,
          });
        },
      }).catch((e) => {
        if (!alive || ctl.signal.aborted) return;
        setPoints(prev => ({...prev, state: 'error', error: (e as Error).message || '点云加载失败'}));
      }).finally(() => {
        abort.signal.removeEventListener('abort', onParentAbort);
      });
    };

    retryPointsRef.current = () => {
      if (denseModeSource) {
        requestDenseFrame(currentWindow, true);
      } else {
        startPointsStream();
      }
    };

    const metadataPromise = camsOnly
      ? Promise.resolve(null)
      : loadColmap4dMetadata(baseUrl, abort.signal, cache).catch(() => null);

    void Promise.all([
      loadColmap4dPayload(baseUrl, 'cameras', abort.signal, cache),
      metadataPromise,
    ])
      .then(async ([p, metadata]) => {
        if (!alive || abort.signal.aborted) return;
        cameraView.current = p.cameraBounds
          ? {
              v: 2,
              mode: 'orbit',
              yaw: 2.365,
              pitch: 0.485,
              fov: 60,
              orbitTarget: p.cameraBounds.center,
              orbitRadius: Math.max(0.2, p.cameraBounds.radius) * 3,
            }
          : undefined;
        postToViewer({type: 'colmap-load-files', files: p.files, name: 'colmap4d preview'});
        if (handshakenRef.current && cameraView.current && frame.current?.contentWindow) {
          frame.current.contentWindow.postMessage(
            {type: 'hololab-viewer-camera', managed: true, has_default: true, view: cameraView.current},
            location.origin,
          );
        }
        setCamerasReady(true);

        if (!camsOnly) {
          const extracted = await extractTimedImages(p.files, p.imageNames);
          if (!alive || abort.signal.aborted) return;
          timedItems = extracted.items;
          if (!currentWindow) currentWindow = extracted.initialWindow;

          const pointSource = metadata?.point_source;
          if (pointSource === 'ray_grid_depth' || pointSource === 'point_map') {
            denseModeSource = pointSource;
            denseIndex = buildDenseTimelineIndex(extracted.records);
            requestDenseFrame(currentWindow);
          } else if (pointSource === 'none' && metadata?.dense_diagnostic) {
            retryPointsRef.current = () => setRetry(n => n + 1);
            setPoints({state: 'error', shown: 0, total: 0, error: metadata.dense_diagnostic});
          } else {
            startPointsStream();
          }

          if (imagesUrl && p.imageNames.length > 0) {
            pumpThumbs();
          } else {
            setThumbs({state: 'loaded', loaded: 0, windowTotal: 0, windowDone: 0, totalImages: 0});
          }
        }
      })
      .catch((e) => {
        if (!alive || (e as Error).name === 'AbortError') return;
        setFatalError((e as Error).message || '相机加载失败');
      });

    return () => {
      alive = false;
      abort.abort();
      pointsAbort?.abort();
      clearDenseActivity();
      denseCache.clear();
      if (flushTimer !== null) window.clearTimeout(flushTimer);
    };
  }, [baseUrl, imagesUrl, camsOnly, refreshToken, retry]);

  const showBootOverlay = !fatalError && (!handshaken || !camerasReady);
  const hasStreamError = points.state === 'error' || thumbs.state === 'error';
  const isStreaming = !camsOnly && camerasReady && !fatalError && (points.state === 'loading' || thumbs.state === 'loading');

  const progressParts: string[] = [];
  if (points.state === 'loading') {
    progressParts.push(
      points.shown > 0
        ? `点云 ${points.shown.toLocaleString()}${points.total > 0 ? ` / ${Math.min(points.total, 200_000).toLocaleString()}` : ''}`
        : '点云加载中…',
    );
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
        <ViewerInteractionShield activate={activate} />
      )}
    </div>
  );
}
