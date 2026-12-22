import { useEffect, useMemo, useRef, useState } from 'react';
import type { Colmap4dTimeMeta, ObservationEntry } from './colmap4dPayload';
import { buildSpacetimeGrid, type SpacetimeBlock } from './colmap4dSpacetime';
import { colmap4dThumbUrl } from './colmap4dThumbs';
import {
  formatDurationNs,
  formatRelativeNs,
  formatSensorLabel,
  formatUtcIsoNs,
  parseExactNs,
} from './colmap4dTime';

const ROW_PALETTE = [
  '#38bdf8',
  '#34d399',
  '#a78bfa',
  '#fbbf24',
  '#f472b6',
  '#fb923c',
  '#2dd4bf',
  '#818cf8',
];
const UNKNOWN_ROW_COLOR = '#94a3b8';
const ZOOM_STEPS = [1, 2, 4, 8, 16, 32];
const LABEL_COL_W = 132;
const BASE_TRACK_W = 560;

export function Colmap4DSpacetimeView({
  imagesUrl,
  meta,
}: {
  imagesUrl: string;
  meta: Colmap4dTimeMeta;
}) {
  const model = useMemo(() => buildSpacetimeGrid(meta), [meta]);
  const [zoom, setZoom] = useState(1);
  const [hovered, setHovered] = useState<{
    obs: ObservationEntry;
    timeNs: bigint | null;
    coincidentCount: number;
  } | null>(null);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const scrollerRef = useRef<HTMLDivElement>(null);

  // Ordered flat list of selectable observations (timed chronologically, then untimed).
  const orderedObs = useMemo(() => {
    const out: ObservationEntry[] = [];
    for (const row of model.rows) {
      for (const b of row.blocks) out.push(b.obs);
    }
    for (const u of model.untimedObservations) out.push(u);
    return out;
  }, [model]);

  useEffect(() => {
    setZoom(1);
    setHovered(null);
    setSelectedId(orderedObs[0]?.id ?? null);
  }, [imagesUrl, meta]);

  const selectedIndex = useMemo(
    () => orderedObs.findIndex(o => o.id === selectedId),
    [orderedObs, selectedId],
  );
  const selectedObs = selectedIndex >= 0 ? orderedObs[selectedIndex] : null;
  const selectedNs = selectedObs
    ? parseExactNs(selectedObs.time_ns_str, selectedObs.time_ns)
    : null;
  const selectedUtc = formatUtcIsoNs(selectedNs);

  const trackWidth = Math.round(BASE_TRACK_W * zoom);

  // Compute time-axis ruler ticks in exact BigInt nanoseconds.
  const ticks = useMemo(() => {
    if (model.minTimeNs === null || model.domainNs === null) return [];
    if (model.domainNs === 0n) {
      return [{ frac: 0, label: '+0.000s' }];
    }
    const tickCount = Math.min(16, Math.max(4, Math.round(4 * zoom)));
    const result: Array<{ frac: number; label: string }> = [];
    for (let i = 0; i <= tickCount; i++) {
      const offsetNs = (model.domainNs * BigInt(i)) / BigInt(tickCount);
      result.push({
        frac: i / tickCount,
        label: formatRelativeNs(model.minTimeNs + offsetNs, model.minTimeNs),
      });
    }
    return result;
  }, [model.minTimeNs, model.domainNs, zoom]);

  const stepZoom = (dir: -1 | 1) => {
    const idx = ZOOM_STEPS.findIndex(z => z >= zoom);
    const cur = idx >= 0 ? idx : ZOOM_STEPS.length - 1;
    const next = Math.max(0, Math.min(ZOOM_STEPS.length - 1, cur + dir));
    setZoom(ZOOM_STEPS[next]);
  };

  const renderBlock = (
    block: SpacetimeBlock,
    rowColor: string,
    rowHeight: number,
    maxLanes: number,
  ) => {
    const isSinglePoint = model.domainNs === null || model.domainNs === 0n;
    const rawLeft = isSinglePoint ? 12 : block.xFrac * trackWidth;
    const rawW =
      block.widthFrac > 0
        ? block.widthFrac * trackWidth
        : isSinglePoint
          ? 28
          : Math.max(6, Math.min(18, trackWidth / Math.max(model.timedCount, 12)));
    // Keep dense blocks legible (>= 4px visual floor) while preserving exact true-time left edge.
    const widthPx = Math.max(4, Math.min(trackWidth - 4, rawW));
    const leftPx = Math.max(0, Math.min(trackWidth - widthPx, rawLeft));
    const laneH = Math.max(8, Math.floor((rowHeight - 6) / maxLanes));
    const topPx = 3 + block.laneIndex * laneH;
    const selected = block.obs.id === selectedId;
    const utc = formatUtcIsoNs(block.timeNs);
    const title = [
      `${block.obs.name} (image_id=${block.obs.id})`,
      `机位: ${formatSensorLabel(block.obs.sensor_id, block.obs.sensor_name)} · 内参 camera_id=${block.obs.camera_id}`,
      `时间: ${formatRelativeNs(block.timeNs, model.minTimeNs)} (${block.timeNs.toString()} ns)`,
      utc ? `UTC: ${utc}` : null,
      block.coincidentCount > 1 ? `同刻重合: ${block.coincidentCount} 张` : null,
    ]
      .filter(Boolean)
      .join('\n');

    return (
      <button
        key={block.obs.id}
        type="button"
        data-spacetime-block={block.obs.id}
        data-sensor-id={block.obs.sensor_id ?? 'unknown'}
        title={title}
        onMouseEnter={() =>
          setHovered({
            obs: block.obs,
            timeNs: block.timeNs,
            coincidentCount: block.coincidentCount,
          })
        }
        onMouseLeave={() => setHovered(null)}
        onClick={() => setSelectedId(block.obs.id)}
        style={{
          position: 'absolute',
          left: `${leftPx}px`,
          top: `${topPx}px`,
          width: `${widthPx}px`,
          height: `${Math.max(7, laneH - 2)}px`,
          padding: 0,
          border: selected ? '1.5px solid #ffffff' : '1px solid rgba(15, 23, 42, 0.85)',
          borderRadius: 2,
          background: rowColor,
          opacity: selected ? 1 : 0.86,
          boxShadow: selected ? '0 0 0 1px #38bdf8' : undefined,
          cursor: 'pointer',
          boxSizing: 'border-box',
        }}
      />
    );
  };

  const durationStr = formatDurationNs(model.minTimeNs, model.maxTimeNs);
  const originUtc = formatUtcIsoNs(model.minTimeNs);
  const activeInspect = hovered ?? (selectedObs ? { obs: selectedObs, timeNs: selectedNs, coincidentCount: 1 } : null);

  return (
    <div
      className="nodrag nowheel"
      data-colmap4d-spacetime=""
      style={{
        width: '100%',
        background: '#0b0e14',
        color: '#e5e7eb',
        borderRadius: 'var(--radius-sm, 4px)',
        padding: 10,
        boxSizing: 'border-box',
        display: 'flex',
        flexDirection: 'column',
        gap: 8,
        fontFamily: 'var(--font-mono, monospace)',
        fontSize: 10,
      }}
    >
      {/* Top summary + zoom toolbar */}
      <div
        style={{
          display: 'flex',
          flexWrap: 'wrap',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 6,
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
          <span
            style={{
              padding: '1px 6px',
              borderRadius: 3,
              background: 'rgba(56, 189, 248, 0.16)',
              border: '1px solid rgba(56, 189, 248, 0.4)',
              color: '#7dd3fc',
            }}
          >
            时空视图 · {model.timedCount} 有时观测
          </span>
          <span style={{ color: '#94a3b8' }}>
            {model.rows.length} 行{model.hasSensorsTable ? ' (物理机位)' : ' (机位未知)'}
          </span>
          {durationStr !== null && (
            <span
              style={{ color: '#93c5fd' }}
              title={originUtc ? `最早曝光 UTC: ${originUtc}` : undefined}
            >
              跨度 {durationStr}
            </span>
          )}
          <span
            data-spacetime-clock-domain=""
            style={{
              padding: '1px 5px',
              borderRadius: 3,
              background: model.clockDomain
                ? 'rgba(148, 163, 184, 0.12)'
                : 'rgba(245, 158, 11, 0.16)',
              color: model.clockDomain ? '#cbd5e1' : '#fcd34d',
            }}
            title={
              model.clockDomain
                ? `单一时钟域: ${model.clockDomain}（绝不跨时钟域伪同步）`
                : '未声明 clock_domain，严禁跨模型/跨时钟域合并同步'
            }
          >
            {model.clockDomain ?? '未声明时钟域'}
          </span>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
          <button
            type="button"
            aria-label="缩小时间轴"
            onClick={() => stepZoom(-1)}
            disabled={zoom <= ZOOM_STEPS[0]}
            style={{
              padding: '1px 6px',
              borderRadius: 3,
              border: '1px solid rgba(255,255,255,0.2)',
              background: 'rgba(255,255,255,0.06)',
              color: zoom <= ZOOM_STEPS[0] ? '#64748b' : '#fff',
              cursor: zoom <= ZOOM_STEPS[0] ? 'default' : 'pointer',
            }}
          >
            −
          </button>
          <span data-spacetime-zoom="" style={{ minWidth: 28, textAlign: 'center', color: '#cbd5e1' }}>
            {zoom}×
          </span>
          <button
            type="button"
            aria-label="放大时间轴"
            onClick={() => stepZoom(1)}
            disabled={zoom >= ZOOM_STEPS[ZOOM_STEPS.length - 1]}
            style={{
              padding: '1px 6px',
              borderRadius: 3,
              border: '1px solid rgba(255,255,255,0.2)',
              background: 'rgba(255,255,255,0.06)',
              color: zoom >= ZOOM_STEPS[ZOOM_STEPS.length - 1] ? '#64748b' : '#fff',
              cursor: zoom >= ZOOM_STEPS[ZOOM_STEPS.length - 1] ? 'default' : 'pointer',
            }}
          >
            +
          </button>
          <button
            type="button"
            onClick={() => setZoom(1)}
            style={{
              padding: '1px 6px',
              borderRadius: 3,
              border: '1px solid rgba(255,255,255,0.2)',
              background: 'rgba(255,255,255,0.06)',
              color: '#cbd5e1',
              cursor: 'pointer',
            }}
          >
            适应
          </button>
        </div>
      </div>

      {/* Explicit width semantics legend */}
      <div
        data-spacetime-width-legend=""
        style={{
          color: '#94a3b8',
          fontSize: 10,
          lineHeight: 1.35,
        }}
      >
        {model.widthLegend}
      </div>

      {/* Scrollable 2D grid */}
      {model.timedCount > 0 ? (
        <div
          ref={scrollerRef}
          onWheel={e => {
            if (e.ctrlKey || e.metaKey) {
              e.preventDefault();
              stepZoom(e.deltaY < 0 ? 1 : -1);
            }
          }}
          style={{
            width: '100%',
            maxHeight: 230,
            overflowX: 'auto',
            overflowY: 'auto',
            border: '1px solid rgba(148, 163, 184, 0.22)',
            borderRadius: 4,
            background: '#070a10',
          }}
        >
          <div style={{ width: `${LABEL_COL_W + trackWidth + 16}px`, minWidth: '100%' }}>
            {/* Time ruler header */}
            <div
              style={{
                display: 'flex',
                position: 'sticky',
                top: 0,
                zIndex: 4,
                background: '#0f172a',
                borderBottom: '1px solid rgba(148, 163, 184, 0.22)',
                height: 22,
                alignItems: 'center',
              }}
            >
              <div
                style={{
                  position: 'sticky',
                  left: 0,
                  zIndex: 5,
                  width: `${LABEL_COL_W}px`,
                  flexShrink: 0,
                  padding: '0 6px',
                  boxSizing: 'border-box',
                  background: '#0f172a',
                  borderRight: '1px solid rgba(148, 163, 184, 0.2)',
                  color: '#94a3b8',
                }}
              >
                机位 \ 观测时间
              </div>
              <div style={{ position: 'relative', width: `${trackWidth}px`, height: '100%', flexShrink: 0 }}>
                {ticks.map((tk, idx) => (
                  <span
                    key={idx}
                    style={{
                      position: 'absolute',
                      left: `${tk.frac * trackWidth}px`,
                      transform:
                        idx === ticks.length - 1
                          ? 'translateX(-100%)'
                          : idx === 0
                            ? 'none'
                            : 'translateX(-50%)',
                      top: 3,
                      color: '#94a3b8',
                      whiteSpace: 'nowrap',
                      fontSize: 9,
                    }}
                  >
                    {tk.label}
                  </span>
                ))}
              </div>
            </div>

            {/* Physical sensor rows */}
            {model.rows.map((row, rowIdx) => {
              const rowColor = row.isUnknown
                ? UNKNOWN_ROW_COLOR
                : ROW_PALETTE[rowIdx % ROW_PALETTE.length];
              const rowHeight = Math.max(24, row.maxLanes * 12 + 8);
              return (
                <div
                  key={row.rowKey}
                  data-spacetime-row={row.rowKey}
                  style={{
                    display: 'flex',
                    height: `${rowHeight}px`,
                    borderBottom: '1px solid rgba(148, 163, 184, 0.12)',
                    alignItems: 'center',
                  }}
                >
                  <div
                    title={`${row.label} · ${row.timedCount} 张有时观测${row.untimedCount > 0 ? ` · ${row.untimedCount} 张缺时间` : ''}`}
                    style={{
                      position: 'sticky',
                      left: 0,
                      zIndex: 3,
                      width: `${LABEL_COL_W}px`,
                      height: '100%',
                      flexShrink: 0,
                      padding: '0 6px',
                      boxSizing: 'border-box',
                      background: '#0b101b',
                      borderRight: '1px solid rgba(148, 163, 184, 0.2)',
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 4,
                    }}
                  >
                    <span
                      style={{
                        color: row.isUnknown ? '#cbd5e1' : rowColor,
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                      }}
                    >
                      {row.label}
                    </span>
                    <span style={{ color: '#64748b', flexShrink: 0 }}>{row.timedCount}</span>
                  </div>
                  <div
                    style={{
                      position: 'relative',
                      width: `${trackWidth}px`,
                      height: '100%',
                      flexShrink: 0,
                    }}
                  >
                    {row.blocks.map(b => renderBlock(b, rowColor, rowHeight, row.maxLanes))}
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      ) : (
        <div
          style={{
            padding: '14px 10px',
            border: '1px dashed rgba(148, 163, 184, 0.28)',
            borderRadius: 4,
            textAlign: 'center',
            color: '#94a3b8',
          }}
        >
          无带时间戳的观测图像，未在时间轴伪造位置。
        </div>
      )}

      {/* Live hover / active readout strip */}
      {activeInspect && (
        <div
          data-spacetime-hover-bar=""
          style={{
            display: 'flex',
            flexWrap: 'wrap',
            justifyContent: 'space-between',
            gap: 6,
            padding: '4px 6px',
            borderRadius: 3,
            background: '#111827',
            border: '1px solid rgba(148, 163, 184, 0.2)',
            color: '#cbd5e1',
          }}
        >
          <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
            {hovered ? '悬停' : '选中'}: #{activeInspect.obs.id} · {activeInspect.obs.name} ·{' '}
            <span style={{ color: '#6ee7b7' }}>
              {formatSensorLabel(activeInspect.obs.sensor_id, activeInspect.obs.sensor_name)}
            </span>{' '}
            · 内参#{activeInspect.obs.camera_id}
            {activeInspect.coincidentCount > 1 ? ` · 同刻×${activeInspect.coincidentCount}` : ''}
          </span>
          <span style={{ color: '#93c5fd', flexShrink: 0 }}>
            {formatRelativeNs(activeInspect.timeNs, model.minTimeNs)}
            {activeInspect.timeNs !== null ? ` (${activeInspect.timeNs.toString()} ns)` : ''}
          </span>
        </div>
      )}

      {/* Untimed observations explicit list (never fabricated onto timeline!) */}
      {model.untimedObservations.length > 0 && (
        <div
          data-spacetime-untimed=""
          style={{
            padding: '6px 8px',
            borderRadius: 4,
            background: 'rgba(245, 158, 11, 0.08)',
            border: '1px solid rgba(245, 158, 11, 0.3)',
            display: 'flex',
            flexDirection: 'column',
            gap: 4,
          }}
        >
          <div style={{ color: '#fcd34d' }}>
            缺少时间戳的观测（{model.untimedObservations.length} 张 · 未放置在时间轴上）
          </div>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4, maxHeight: 54, overflowY: 'auto' }}>
            {model.untimedObservations.map(obs => {
              const active = obs.id === selectedId;
              return (
                <button
                  key={obs.id}
                  type="button"
                  onClick={() => setSelectedId(obs.id)}
                  style={{
                    padding: '1px 6px',
                    borderRadius: 3,
                    border: active
                      ? '1px solid #ffffff'
                      : '1px solid rgba(245, 158, 11, 0.35)',
                    background: active ? 'rgba(245, 158, 11, 0.3)' : 'rgba(15, 23, 42, 0.7)',
                    color: '#fde68a',
                    cursor: 'pointer',
                    fontSize: 10,
                    fontFamily: 'inherit',
                  }}
                >
                  #{obs.id} {obs.name} ({formatSensorLabel(obs.sensor_id, obs.sensor_name)})
                </button>
              );
            })}
          </div>
        </div>
      )}

      {/* Selected observation image preview card */}
      {selectedObs && (
        <div
          data-spacetime-preview-card=""
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 10,
            padding: 6,
            borderRadius: 4,
            background: '#0f172a',
            border: '1px solid rgba(148, 163, 184, 0.22)',
          }}
        >
          <div
            style={{
              width: 96,
              height: 72,
              flexShrink: 0,
              background: '#000',
              borderRadius: 3,
              overflow: 'hidden',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
            }}
          >
            {imagesUrl ? (
              <img
                src={colmap4dThumbUrl(imagesUrl, selectedObs.name)}
                alt={selectedObs.name}
                style={{ maxWidth: '100%', maxHeight: '100%', objectFit: 'contain', display: 'block' }}
              />
            ) : (
              <span style={{ color: '#64748b' }}>无图</span>
            )}
          </div>
          <div style={{ flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', gap: 3 }}>
            <div style={{ color: '#f1f5f9', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
              {selectedObs.name}
            </div>
            <div style={{ color: '#94a3b8' }}>
              image_id={selectedObs.id} · {formatSensorLabel(selectedObs.sensor_id, selectedObs.sensor_name)} · camera_id={selectedObs.camera_id} · {selectedObs.has_pose ? '有位姿' : '未标定位姿'}
            </div>
            <div style={{ color: '#93c5fd' }}>
              {formatRelativeNs(selectedNs, model.minTimeNs)}
              {selectedNs !== null ? ` · ${selectedNs.toString()} ns` : ''}
              {selectedUtc ? ` · ${selectedUtc}` : ''}
            </div>
          </div>
          {orderedObs.length > 1 && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 4, flexShrink: 0 }}>
              <button
                type="button"
                aria-label="上一观测"
                disabled={selectedIndex <= 0}
                onClick={() => selectedIndex > 0 && setSelectedId(orderedObs[selectedIndex - 1].id)}
                style={{
                  padding: '2px 7px',
                  borderRadius: 3,
                  border: '1px solid rgba(255,255,255,0.2)',
                  background: 'rgba(255,255,255,0.06)',
                  color: selectedIndex <= 0 ? '#64748b' : '#fff',
                  cursor: selectedIndex <= 0 ? 'default' : 'pointer',
                }}
              >
                ‹
              </button>
              <button
                type="button"
                aria-label="下一观测"
                disabled={selectedIndex < 0 || selectedIndex >= orderedObs.length - 1}
                onClick={() =>
                  selectedIndex >= 0 &&
                  selectedIndex < orderedObs.length - 1 &&
                  setSelectedId(orderedObs[selectedIndex + 1].id)
                }
                style={{
                  padding: '2px 7px',
                  borderRadius: 3,
                  border: '1px solid rgba(255,255,255,0.2)',
                  background: 'rgba(255,255,255,0.06)',
                  color:
                    selectedIndex < 0 || selectedIndex >= orderedObs.length - 1 ? '#64748b' : '#fff',
                  cursor:
                    selectedIndex < 0 || selectedIndex >= orderedObs.length - 1
                      ? 'default'
                      : 'pointer',
                }}
              >
                ›
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
