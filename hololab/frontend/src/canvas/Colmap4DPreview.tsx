import { useEffect, useMemo, useRef, useState } from 'react';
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
  loadColmap4dMetadata,
  loadColmap4dPayload,
  parseColmap4dTimeMeta,
  streamColmap4dPoints,
  type Colmap4dTimeMeta,
  type SensorSummaryEntry,
  type UnposedImageEntry,
} from './colmap4dPayload';
import {
  formatRelativeNs,
  formatSensorLabel,
  formatUtcIsoNs,
  parseExactNs,
} from './colmap4dTime';
import { Colmap4DSpacetimeView } from './Colmap4DSpacetimeView';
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

function UnposedColmap4DViewer({
  imagesUrl,
  meta,
}: {
  imagesUrl: string;
  meta: Colmap4dTimeMeta;
}) {
  const allFrames: UnposedImageEntry[] = meta.unposed_images ?? [];
  const sensors: SensorSummaryEntry[] = meta.sensors ?? [];
  const hasSensorsTable = meta.has_sensors_table === true;
  const unattributedCount = meta.unattributed_image_count ?? 0;

  const [sensorFilter, setSensorFilter] = useState<string>('all');
  const [index, setIndex] = useState(0);
  const [playing, setPlaying] = useState(false);

  useEffect(() => {
    setSensorFilter('all');
    setIndex(0);
    setPlaying(false);
  }, [imagesUrl, allFrames.length]);

  const frames = useMemo(() => {
    if (sensorFilter === 'all') return allFrames;
    if (sensorFilter === 'unattributed') {
      return allFrames.filter(f => f.sensor_id === null || f.sensor_id === undefined);
    }
    if (sensorFilter.startsWith('id:')) {
      const targetId = Number(sensorFilter.slice(3));
      return allFrames.filter(f => f.sensor_id === targetId);
    }
    return allFrames;
  }, [allFrames, sensorFilter]);

  useEffect(() => {
    setIndex(0);
    setPlaying(false);
  }, [sensorFilter]);

  useEffect(() => {
    if (!playing || frames.length <= 1) return;
    const id = window.setInterval(() => {
      setIndex(prev => (prev + 1) % frames.length);
    }, 100);
    return () => window.clearInterval(id);
  }, [playing, frames.length]);

  const safeIdx = Math.min(index, Math.max(0, frames.length - 1));
  const current = frames[safeIdx];
  const originNs = useMemo(() => {
    let minNs: bigint | null = null;
    for (const f of allFrames) {
      const t = parseExactNs(f.time_ns_str, f.time_ns);
      if (t !== null && (minNs === null || t < minNs)) {
        minNs = t;
      }
    }
    return minNs;
  }, [allFrames]);

  const currentNs = current ? parseExactNs(current.time_ns_str, current.time_ns) : null;
  const currentUtc = formatUtcIsoNs(currentNs);

  const seg = meta.segment_info;
  const segLabel =
    seg && typeof seg.segment_index === 'number' && typeof seg.segment_count === 'number'
      ? `分段 ${seg.segment_index + 1}/${seg.segment_count}`
      : meta.pi4_stage || 'Stage 1';

  const stripStart = Math.max(0, Math.min(safeIdx - 3, Math.max(0, frames.length - 7)));
  const stripFrames = frames.slice(stripStart, stripStart + 7);

  const sensorBadgeText = hasSensorsTable
    ? `机位 ${meta.sensors_count ?? sensors.length}`
    : '机位 未知';
  const sensorBadgeTitle = hasSensorsTable
    ? `物理机位表 sensors.bin：共 ${meta.sensors_count ?? sensors.length} 个机位（独立于内参 cameras=${meta.cameras_count ?? '?'}，非 COLMAP rig）`
    : `未声明 sensors.bin（物理机位未知；内参表 cameras=${meta.cameras_count ?? '?'}，不代表物理机位数）`;

  return (
    <div
      className="nodrag nowheel"
      data-colmap4d-mode="unposed-temporal"
      style={{
        width: '100%',
        minHeight: 360,
        background: '#0b0e14',
        color: '#e5e7eb',
        borderRadius: 'var(--radius-sm, 4px)',
        padding: 10,
        boxSizing: 'border-box',
        display: 'flex',
        flexDirection: 'column',
        gap: 8,
        fontFamily: 'var(--font-sans, sans-serif)',
      }}
    >
      <div
        style={{
          display: 'flex',
          flexWrap: 'wrap',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 6,
          fontSize: 11,
        }}
      >
        <div style={{display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap'}}>
          <span
            style={{
              padding: '2px 6px',
              borderRadius: 3,
              background: 'rgba(59, 130, 246, 0.2)',
              border: '1px solid rgba(96, 165, 250, 0.4)',
              color: '#93c5fd',
              fontFamily: 'var(--font-mono, monospace)',
            }}
          >
            COLMAP4D v2 · 未标定位姿
          </span>
          <span style={{color: '#cbd5e1'}}>{segLabel}</span>
          <span style={{color: '#94a3b8'}}>{allFrames.length} 帧</span>
          <span
            data-colmap4d-sensors-badge=""
            title={sensorBadgeTitle}
            style={{
              padding: '1px 6px',
              borderRadius: 3,
              background: hasSensorsTable ? 'rgba(16, 185, 129, 0.16)' : 'rgba(148, 163, 184, 0.14)',
              border: hasSensorsTable
                ? '1px solid rgba(52, 211, 153, 0.4)'
                : '1px solid rgba(148, 163, 184, 0.3)',
              color: hasSensorsTable ? '#6ee7b7' : '#cbd5e1',
              fontFamily: 'var(--font-mono, monospace)',
            }}
          >
            {sensorBadgeText}
          </span>
          {typeof meta.cameras_count === 'number' && (
            <span
              data-colmap4d-intrinsics-badge=""
              title="cameras.bin 内参标定条数（非物理机位数）"
              style={{color: '#94a3b8', fontFamily: 'var(--font-mono, monospace)', fontSize: 10}}
            >
              内参 {meta.cameras_count}
            </span>
          )}
          {hasSensorsTable && unattributedCount > 0 && (
            <span
              style={{color: '#fbbf24', fontFamily: 'var(--font-mono, monospace)', fontSize: 10}}
              title="sensor_id 为空的图像数量"
            >
              未归属 {unattributedCount}
            </span>
          )}
        </div>
        <div style={{display: 'flex', alignItems: 'center', gap: 6}}>
          {hasSensorsTable && (sensors.length > 0 || unattributedCount > 0) && (
            <select
              aria-label="按机位筛选"
              data-colmap4d-sensor-filter=""
              value={sensorFilter}
              onChange={e => setSensorFilter(e.target.value)}
              style={{
                background: '#111827',
                color: '#e5e7eb',
                border: '1px solid rgba(255,255,255,0.2)',
                borderRadius: 3,
                fontSize: 10,
                padding: '2px 4px',
                fontFamily: 'var(--font-mono, monospace)',
                maxWidth: 180,
              }}
            >
              <option value="all">全部机位 ({allFrames.length})</option>
              {sensors.map(s => (
                <option key={s.sensor_id} value={`id:${s.sensor_id}`}>
                  {formatSensorLabel(s.sensor_id, s.name)} ({s.image_count})
                </option>
              ))}
              {unattributedCount > 0 && (
                <option value="unattributed">未知机位 ({unattributedCount})</option>
              )}
            </select>
          )}
          {meta.clock_domain && (
            <span
              title={`clock_domain: ${meta.clock_domain}`}
              style={{
                color: '#94a3b8',
                fontFamily: 'var(--font-mono, monospace)',
                fontSize: 10,
                maxWidth: 180,
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
              }}
            >
              {meta.clock_domain}
            </span>
          )}
        </div>
      </div>

      <div
        style={{
          position: 'relative',
          height: 240,
          background: '#000',
          borderRadius: 4,
          overflow: 'hidden',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
        }}
      >
        {current ? (
          <img
            src={colmap4dThumbUrl(imagesUrl, current.name)}
            alt={current.name}
            style={{
              maxWidth: '100%',
              maxHeight: '100%',
              objectFit: 'contain',
              display: 'block',
            }}
          />
        ) : (
          <span style={{fontSize: 12, color: '#94a3b8'}}>当前筛选下无可显示帧</span>
        )}
      </div>

      {current && (
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 8,
            fontSize: 11,
            fontFamily: 'var(--font-mono, monospace)',
            color: '#cbd5e1',
          }}
        >
          <span
            title={`${current.name} · ${formatSensorLabel(current.sensor_id, current.sensor_name)} · camera_id=${current.camera_id}`}
            style={{
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
              minWidth: 0,
            }}
          >
            #{safeIdx + 1}/{frames.length} · {current.name} ·{' '}
            <span
              data-colmap4d-frame-sensor=""
              style={{color: current.sensor_id !== null && current.sensor_id !== undefined ? '#6ee7b7' : '#94a3b8'}}
            >
              {formatSensorLabel(current.sensor_id, current.sensor_name)}
            </span>
          </span>
          <span
            data-colmap4d-frame-time=""
            title={currentUtc ? `${currentUtc} (${currentNs?.toString()} ns)` : (currentNs !== null ? `${currentNs.toString()} ns` : '无时间戳')}
            style={{flexShrink: 0, color: '#93c5fd'}}
          >
            {formatRelativeNs(currentNs, originNs)}
            {currentNs !== null ? ` (${currentNs.toString()} ns)` : ''}
          </span>
        </div>
      )}

      {frames.length > 1 && (
        <div style={{display: 'flex', alignItems: 'center', gap: 8}}>
          <button
            type="button"
            onClick={() => setPlaying(p => !p)}
            style={{
              padding: '2px 8px',
              fontSize: 11,
              borderRadius: 3,
              border: '1px solid rgba(255,255,255,0.22)',
              background: playing ? 'rgba(59,130,246,0.35)' : 'rgba(255,255,255,0.08)',
              color: '#fff',
              cursor: 'pointer',
              flexShrink: 0,
            }}
          >
            {playing ? '暂停' : '播放'}
          </button>
          <button
            type="button"
            onClick={() => {
              setPlaying(false);
              setIndex(i => Math.max(0, i - 1));
            }}
            disabled={safeIdx === 0}
            style={{
              padding: '2px 6px',
              fontSize: 11,
              borderRadius: 3,
              border: '1px solid rgba(255,255,255,0.18)',
              background: 'rgba(255,255,255,0.06)',
              color: safeIdx === 0 ? '#64748b' : '#fff',
              cursor: safeIdx === 0 ? 'default' : 'pointer',
            }}
          >
            ‹
          </button>
          <input
            type="range"
            aria-label="帧时间进度条"
            min={0}
            max={frames.length - 1}
            value={safeIdx}
            onChange={e => {
              setPlaying(false);
              setIndex(Number(e.target.value));
            }}
            style={{flex: 1, accentColor: '#60a5fa', cursor: 'pointer'}}
          />
          <button
            type="button"
            onClick={() => {
              setPlaying(false);
              setIndex(i => Math.min(frames.length - 1, i + 1));
            }}
            disabled={safeIdx >= frames.length - 1}
            style={{
              padding: '2px 6px',
              fontSize: 11,
              borderRadius: 3,
              border: '1px solid rgba(255,255,255,0.18)',
              background: 'rgba(255,255,255,0.06)',
              color: safeIdx >= frames.length - 1 ? '#64748b' : '#fff',
              cursor: safeIdx >= frames.length - 1 ? 'default' : 'pointer',
            }}
          >
            ›
          </button>
        </div>
      )}

      {stripFrames.length > 1 && (
        <div
          style={{
            display: 'grid',
            gridTemplateColumns: `repeat(${stripFrames.length}, minmax(0, 1fr))`,
            gap: 4,
          }}
        >
          {stripFrames.map((item, offsetIdx) => {
            const idx = stripStart + offsetIdx;
            const active = idx === safeIdx;
            const itemNs = parseExactNs(item.time_ns_str, item.time_ns);
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => {
                  setPlaying(false);
                  setIndex(idx);
                }}
                title={`${item.name} · ${formatSensorLabel(item.sensor_id, item.sensor_name)} (${formatRelativeNs(itemNs, originNs)})`}
                style={{
                  padding: 0,
                  border: active ? '2px solid #60a5fa' : '1px solid rgba(255,255,255,0.15)',
                  borderRadius: 3,
                  overflow: 'hidden',
                  background: '#000',
                  height: 44,
                  cursor: 'pointer',
                }}
              >
                <img
                  src={colmap4dThumbUrl(imagesUrl, item.name)}
                  alt={item.name}
                  loading="lazy"
                  style={{width: '100%', height: '100%', objectFit: 'cover', display: 'block'}}
                />
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}

export function Colmap4DPreview({baseUrl, imagesUrl, camsOnly = false, refreshToken = 0, viewMode = '4d', onMissingTables}: {
  baseUrl: string; imagesUrl: string; camsOnly?: boolean; refreshToken?: number; viewMode?: '4d' | 'spacetime'; onMissingTables?: () => Promise<boolean>;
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
  const [loadedCameras, setLoadedCameras] = useState<{baseUrl: string; boundsView: WorkflowViewerView | null} | null>(null);
  const [unposedMeta, setUnposedMeta] = useState<Colmap4dTimeMeta | null>(null);
  const [posedMeta, setPosedMeta] = useState<Colmap4dTimeMeta | null>(null);
  const camerasReady = loadedCameras?.baseUrl === baseUrl;
  const [fatalError, setFatalError] = useState<string | null>(null);
  const [retry, setRetry] = useState(0);
  const [points, setPoints] = useState<PointsStatus>({state: 'idle', shown: 0, total: 0});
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
    if (!target || !cameraReady || !camerasReady || !viewer_view_loaded || sentWorkflowDefaultRef.current) {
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
    setUnposedMeta(null);
    setPosedMeta(null);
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

        // Unposed Stage-1 colmap4d.v2 segments (e.g. pi4-window-segment): NEVER fabricate
        // fake 3D camera poses; render the honest temporal image viewer instead.
        if (
          timeMeta &&
          timeMeta.has_poses === false &&
          Array.isArray(timeMeta.unposed_images) &&
          timeMeta.unposed_images.length > 0
        ) {
          setUnposedMeta(timeMeta);
          setLoadedCameras({baseUrl, boundsView: null});
          setPoints({state: 'loaded', shown: 0, total: 0});
          setThumbs({
            state: 'loaded',
            loaded: timeMeta.unposed_images.length,
            windowTotal: timeMeta.unposed_images.length,
            windowDone: timeMeta.unposed_images.length,
            totalImages: timeMeta.unposed_images.length,
          });
          return;
        }

        const boundsView = buildColmap4dBoundsView(p.cameraBounds);
        setPosedMeta(timeMeta);
        postToViewer({type: 'colmap-load-files', files: p.files, name: 'colmap4d preview'});
        setLoadedCameras({baseUrl, boundsView});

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

  if (unposedMeta && !fatalError) {
    return viewMode === 'spacetime'
      ? <Colmap4DSpacetimeView imagesUrl={imagesUrl} meta={unposedMeta} />
      : <UnposedColmap4DViewer imagesUrl={imagesUrl} meta={unposedMeta} />;
  }

  const showSpacetime = viewMode === 'spacetime' && !fatalError && Boolean(posedMeta);

  return (
    <div
      ref={wrapperRef}
      className="nodrag nowheel"
      data-viewer-interaction={activated ? 'active' : 'inactive'}
      data-wheel-owner={activated ? 'local' : undefined}
      style={{position: 'relative', width: '100%'}}
    >
      {showSpacetime && posedMeta && (
        <Colmap4DSpacetimeView imagesUrl={imagesUrl} meta={posedMeta} />
      )}
      <div style={{position: 'relative', width: '100%', display: showSpacetime ? 'none' : 'block'}}>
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
    </div>
  );
}
