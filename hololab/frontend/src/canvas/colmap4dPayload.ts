/** HTTP/Blob bridge only. Source decoding, sampling and stat live in colmap4d.preview. */
import { colmap4dUrl } from './colmap4dUrls';

export type Colmap4dPointSource = 'points3d' | 'point_map' | 'none';

export interface ComponentSizes {
  cameras_bytes: number;
  points_bytes: number;
  images_bytes: number | null;
  points_geometry_bytes: number;
  points_time_bytes: number;
  image_size_error?: string | null;
  format?: string;
  format_version?: number;
  cameras_count?: number | null;
  images_count?: number | null;
  posed_image_count?: number | null;
  unposed_image_count?: number | null;
  points3d_count?: number | null;
  tracks_count?: number | null;
  sensors_count?: number | null;
  has_sensors_table?: boolean;
  clock_domain?: string | null;
  pi4_stage?: string | null;
  point_source?: Colmap4dPointSource;
  dense_sources?: string[];
  dense_image_count?: number | null;
  dense_total_pixels?: number | null;
  dense_source_format?: string | null;
  dense_fields?: string[];
  dense_diagnostic?: string | null;
}

export interface SensorSummaryEntry {
  sensor_id: number;
  name: string | null;
  image_count: number;
}

export interface UnposedImageEntry {
  id: number;
  camera_id: number;
  sensor_id?: number | null;
  sensor_name?: string | null;
  name: string;
  has_pose?: boolean;
  time_ns: number | null;
  time_ns_str?: string | null;
}

export type ObservationEntry = UnposedImageEntry;

export interface Colmap4dTimeMeta {
  format?: string;
  format_version?: number;
  clock_domain?: string | null;
  time_convention?: string | null;
  has_poses?: boolean;
  cameras_count?: number;
  posed_image_count?: number;
  unposed_image_count?: number;
  points3d_count?: number;
  tracks_count?: number;
  has_sensors_table?: boolean;
  sensors_count?: number | null;
  attributed_image_count?: number;
  unattributed_image_count?: number;
  sensors?: SensorSummaryEntry[];
  pi4_stage?: string | null;
  time_range_ns?: [number, number] | null;
  time_range_ns_str?: [string, string] | null;
  observations?: ObservationEntry[];
  unposed_images?: UnposedImageEntry[];
  segment_info?: {
    segment_index?: number;
    segment_count?: number;
    frame_count?: number;
    overlap_frames?: number;
  };
}

export async function parseColmap4dTimeMeta(
  files: Array<{name: string; blob: Blob}>,
): Promise<Colmap4dTimeMeta | null> {
  const file = files.find(f => f.name === 'time_meta.json');
  if (!file) return null;
  try {
    const parsed = JSON.parse(await file.blob.text());
    return parsed && typeof parsed === 'object' ? (parsed as Colmap4dTimeMeta) : null;
  } catch {
    return null;
  }
}
interface WireFile {
  name: string;
  base64: string;
}
interface WirePreview {
  files: WireFile[];
  total: number;
  shown: number;
  image_names: string[];
  estimated: boolean;
  camera_bounds: {center: number[]; radius: number} | null;
  next_offset: number | null;
}
interface WirePointChunk {
  format: string;
  part: string;
  point_source?: Colmap4dPointSource;
  chunk_index?: number;
  total?: number;
  shown?: number;
  chunk_shown?: number;
  done?: boolean;
  error?: string;
  files?: WireFile[];
  tracks_mode?: Colmap4dTracksMode;
  total_tracks?: number;
  selected_tracks?: number;
  sampled_tracks?: boolean;
  untracked_total?: number;
  untracked_shown?: number;
  target_shown?: number;
}
export interface Colmap4dPointChunk {
  chunkIndex: number;
  total: number;
  shown: number;
  chunkShown: number;
  done: boolean;
  files: {name: string; blob: Blob}[];
  tracksMode?: Colmap4dTracksMode;
  totalTracks?: number;
  selectedTracks?: number;
  sampledTracks?: boolean;
  untrackedTotal?: number;
  untrackedShown?: number;
  targetShown?: number;
}
function decodeWireFiles(files: WireFile[]) {
  return files.map(file => ({
    name: file.name,
    blob: new Blob([Uint8Array.from(atob(file.base64), char => char.charCodeAt(0))]),
  }));
}
export function colmap4dRequestUrl(
  proxyUrl: string,
  part: 'metadata' | 'cameras' | 'points' | 'tracks',
  params?: Record<string, string | number | boolean | undefined>,
) {
  const path = colmap4dUrl(proxyUrl);
  const match = /^\/proxy\/([^/]+)\/(.+)$/.exec(path);
  if (!match) throw new Error('Expected handle proxy_url with a directory');
  const query = new URLSearchParams({part});
  if (params) {
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined) query.set(k, String(v));
    }
  }
  return `/proxy/${match[1]}/_format/colmap4d/${match[2]}?${query.toString()}`;
}
async function request<T>(
  proxyUrl: string,
  part: 'metadata' | 'cameras' | 'points' | 'tracks',
  signal: AbortSignal,
  cache?: RequestCache,
  params?: Record<string, string | number | boolean | undefined>,
): Promise<T> {
  const r = await fetch(colmap4dRequestUrl(proxyUrl, part, params), {signal, cache});
  if (!r.ok) {
    const detail = await r.json().then(data => data.detail).catch(() => '');
    throw new Error(`预览接口 HTTP ${r.status}: ${detail || '请确认计算节点已安装 colmap4d>=1.0.5 并更新预览服务'}`);
  }
  const data = await r.json();
  if (data.format !== 'colmap4d' || data.part !== part) throw new Error('Invalid preview response');
  return data.result;
}
export function loadColmap4dMetadata(proxyUrl: string, signal: AbortSignal, cache?: RequestCache) {
  return request<ComponentSizes>(proxyUrl, 'metadata', signal, cache);
}
export const DEFAULT_MAX_TRACKS = 4096;
export type Colmap4dTracksMode = 'sampled' | 'all';

export interface Colmap4dTracksPayload {
  files: {name: string; blob: Blob}[];
  mode: Colmap4dTracksMode;
  maxTracks: number | null;
  totalTracks: number;
  shownTracks: number;
  selectedTracks: number;
  segmentRunCount: number;
  totalVertices: number;
  shownVertices: number;
  gapThresholdNs: number;
  brokenGapCount: number;
  sampled: boolean;
}
interface WireTracksPreview {
  files: WireFile[];
  mode?: Colmap4dTracksMode;
  max_tracks?: number | null;
  total_tracks: number;
  shown_tracks: number;
  selected_tracks?: number;
  segment_run_count: number;
  total_vertices: number;
  shown_vertices: number;
  gap_threshold_ns: number;
  broken_gap_count: number;
  sampled: boolean;
}
export interface LoadColmap4dTracksOptions {
  mode?: Colmap4dTracksMode;
  maxTracks?: number;
  raw?: boolean;
  budget?: number;
}
function parseTracksPreviewHeader(buf: ArrayBuffer) {
  if (buf.byteLength < 56) {
    throw new Error('轨迹二进制数据不完整（头部被截断）');
  }
  const view = new DataView(buf);
  let magic = '';
  for (let i = 0; i < 8; i++) magic += String.fromCharCode(view.getUint8(i));
  if (magic !== 'C4TP0001') {
    throw new Error(`轨迹二进制格式无效: ${magic}`);
  }
  const flags = view.getUint32(8, true);
  const totalTracks = view.getUint32(12, true);
  const shownTracks = view.getUint32(16, true);
  const segmentRunCount = view.getUint32(20, true);
  const totalVertices = Number(view.getBigUint64(24, true));
  const shownVertices = Number(view.getBigUint64(32, true));
  const gapThresholdNs = Number(view.getBigInt64(40, true));
  const brokenGapCount = view.getUint32(48, true);
  return {
    sampled: Boolean(flags & 1),
    totalTracks,
    shownTracks,
    segmentRunCount,
    totalVertices,
    shownVertices,
    gapThresholdNs,
    brokenGapCount,
  };
}
export async function loadColmap4dTracks(
  proxyUrl: string,
  signal: AbortSignal,
  cache?: RequestCache,
  budgetOrOptions: number | LoadColmap4dTracksOptions = {
    mode: 'sampled',
    maxTracks: DEFAULT_MAX_TRACKS,
    raw: true,
  },
): Promise<Colmap4dTracksPayload> {
  const isLegacyBudget = typeof budgetOrOptions === 'number';
  const opts: LoadColmap4dTracksOptions = isLegacyBudget
    ? {budget: budgetOrOptions, raw: false}
    : budgetOrOptions;
  const requestedMode: Colmap4dTracksMode = opts.mode === 'all' ? 'all' : 'sampled';
  const params: Record<string, string | number | boolean | undefined> = {};
  if (isLegacyBudget) {
    params.budget = opts.budget;
  } else if (requestedMode === 'all') {
    params.tracks_mode = 'all';
    if (opts.raw !== false) params.raw = true;
  } else {
    params.tracks_mode = 'sampled';
    params.max_tracks = opts.maxTracks ?? DEFAULT_MAX_TRACKS;
    if (opts.raw !== false) params.raw = true;
  }

  const r = await fetch(colmap4dRequestUrl(proxyUrl, 'tracks', params), {signal, cache});
  if (!r.ok) {
    const detail = await r.json().then(data => data.detail).catch(() => '');
    throw new Error(`轨迹预览接口 HTTP ${r.status}: ${detail || '请确认计算节点已更新预览服务'}`);
  }
  const contentType = (r.headers.get('content-type') || '').toLowerCase();
  if (contentType.includes('application/octet-stream')) {
    const buf = await r.arrayBuffer();
    const hdr = parseTracksPreviewHeader(buf);
    const headerMode = r.headers.get('x-hololab-tracks-mode');
    const headerSampled = r.headers.get('x-hololab-tracks-sampled');
    const sampled = hdr.sampled || headerSampled === 'true';
    if (requestedMode === 'all' && (sampled || (headerMode && headerMode !== 'all'))) {
      throw new Error('计算节点返回的是抽样轨迹而非全量数据，请重试或更新预览服务');
    }
    const resolvedMode: Colmap4dTracksMode =
      headerMode === 'all' ? 'all' : headerMode === 'sampled' ? 'sampled' : requestedMode;
    return {
      files: [{name: 'tracks_preview.bin', blob: new Blob([buf], {type: 'application/octet-stream'})}],
      mode: resolvedMode,
      maxTracks: resolvedMode === 'sampled' ? (opts.maxTracks ?? DEFAULT_MAX_TRACKS) : null,
      totalTracks: hdr.totalTracks,
      shownTracks: hdr.shownTracks,
      selectedTracks: hdr.shownTracks,
      segmentRunCount: hdr.segmentRunCount,
      totalVertices: hdr.totalVertices,
      shownVertices: hdr.shownVertices,
      gapThresholdNs: hdr.gapThresholdNs,
      brokenGapCount: hdr.brokenGapCount,
      sampled,
    };
  }

  const data = await r.json();
  if (data.format !== 'colmap4d' || data.part !== 'tracks' || !data.result) {
    throw new Error('Invalid preview response');
  }
  const p = data.result as WireTracksPreview;
  const sampled = Boolean(p.sampled);
  if (!isLegacyBudget && requestedMode === 'all') {
    const serverConfirmedAll = p.mode === 'all';
    const legacyTruncated = !serverConfirmedAll && (sampled || (p.total_tracks ?? 0) > (p.shown_tracks ?? 0));
    if (sampled || legacyTruncated) {
      throw new Error('当前计算节点预览服务尚未支持全量轨迹加载（仅返回抽样结果），请重启或更新预览服务后重试');
    }
  }
  return {
    files: decodeWireFiles(p.files),
    mode: p.mode ?? (sampled ? 'sampled' : 'all'),
    maxTracks: p.max_tracks ?? null,
    totalTracks: p.total_tracks ?? 0,
    shownTracks: p.shown_tracks ?? 0,
    selectedTracks: p.selected_tracks ?? p.shown_tracks ?? 0,
    segmentRunCount: p.segment_run_count ?? 0,
    totalVertices: p.total_vertices ?? 0,
    shownVertices: p.shown_vertices ?? 0,
    gapThresholdNs: p.gap_threshold_ns ?? 0,
    brokenGapCount: p.broken_gap_count ?? 0,
    sampled,
  };
}
export async function loadColmap4dPayload(proxyUrl: string, part: 'cameras' | 'points', signal: AbortSignal, cache?: RequestCache) {
  const p = await request<WirePreview>(proxyUrl, part, signal, cache);
  return {
    files: decodeWireFiles(p.files),
    total: p.total, shown: p.shown, imageNames: p.image_names, estimated: p.estimated,
    cameraBounds: p.camera_bounds, nextOffset: p.next_offset,
  };
}
export async function streamColmap4dPoints(
  proxyUrl: string,
  options: {
    signal: AbortSignal;
    cache?: RequestCache;
    budget?: number;
    chunk?: number;
    tracksMode?: Colmap4dTracksMode;
    maxTracks?: number;
    onChunk: (chunk: Colmap4dPointChunk) => void;
  },
): Promise<{
  total: number;
  shown: number;
  tracksMode?: Colmap4dTracksMode;
  sampledTracks?: boolean;
  selectedTracks?: number;
  totalTracks?: number;
}> {
  const {signal, cache, budget = 200_000, chunk = 20_000, tracksMode, maxTracks, onChunk} = options;
  const params: Record<string, string | number | boolean | undefined> = {stream: true, budget, chunk};
  if (tracksMode === 'all') {
    params.tracks_mode = 'all';
  } else if (tracksMode === 'sampled' || maxTracks !== undefined) {
    params.tracks_mode = 'sampled';
    params.max_tracks = maxTracks ?? DEFAULT_MAX_TRACKS;
  }
  const url = colmap4dRequestUrl(proxyUrl, 'points', params);
  const r = await fetch(url, {signal, cache});
  if (!r.ok) {
    const detail = await r.json().then(data => data.detail).catch(() => '');
    throw new Error(`点云预览接口 HTTP ${r.status}: ${detail || '请确认计算节点已更新预览服务'}`);
  }
  const contentType = (r.headers.get('content-type') || '').toLowerCase();
  if (!contentType.includes('application/x-ndjson') || !r.body) {
    // Backward-compatible fallback for older compute nodes that return single JSON.
    const data = await r.json();
    if (data.format !== 'colmap4d' || data.part !== 'points' || !data.result) {
      throw new Error('Invalid preview response');
    }
    const result = data.result as WirePreview;
    if (tracksMode === 'all' && result.shown < result.total) {
      throw new Error('当前计算节点预览服务尚未支持全量点云加载，请重启或更新预览服务后重试');
    }
    onChunk({
      chunkIndex: 0,
      total: result.total,
      shown: result.shown,
      chunkShown: result.shown,
      done: true,
      files: decodeWireFiles(result.files),
    });
    return {total: result.total, shown: result.shown};
  }

  const reader = r.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let finished = false;
  let total = 0;
  let shown = 0;
  let resolvedTracksMode: Colmap4dTracksMode | undefined;
  let sampledTracks: boolean | undefined;
  let selectedTracks: number | undefined;
  let totalTracks: number | undefined;

  const consumeLine = (rawLine: string) => {
    const line = rawLine.trim();
    if (!line) return;
    const msg = JSON.parse(line) as WirePointChunk;
    if (msg.format !== 'colmap4d' || msg.part !== 'points') {
      throw new Error('Invalid streamed point chunk');
    }
    if (msg.error) {
      throw new Error(msg.error);
    }
    if (!Array.isArray(msg.files)) {
      throw new Error('Missing files in streamed point chunk');
    }
    total = msg.total ?? total;
    shown = msg.shown ?? shown;
    if (msg.tracks_mode !== undefined) resolvedTracksMode = msg.tracks_mode;
    if (msg.sampled_tracks !== undefined) sampledTracks = msg.sampled_tracks;
    if (msg.selected_tracks !== undefined) selectedTracks = msg.selected_tracks;
    if (msg.total_tracks !== undefined) totalTracks = msg.total_tracks;
    const done = Boolean(msg.done);
    if (done) {
      if (tracksMode === 'all' && resolvedTracksMode !== 'all' && shown < total) {
        throw new Error('当前计算节点预览服务尚未支持全量点云加载（仅返回抽样结果），请重启或更新预览服务后重试');
      }
      finished = true;
    }
    onChunk({
      chunkIndex: msg.chunk_index ?? 0,
      total,
      shown,
      chunkShown: msg.chunk_shown ?? 0,
      done,
      files: decodeWireFiles(msg.files),
      tracksMode: msg.tracks_mode,
      totalTracks: msg.total_tracks,
      selectedTracks: msg.selected_tracks,
      sampledTracks: msg.sampled_tracks,
      untrackedTotal: msg.untracked_total,
      untrackedShown: msg.untracked_shown,
      targetShown: msg.target_shown,
    });
  };

  try {
    while (true) {
      const {value, done} = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, {stream: true});
      let newline = buffer.indexOf('\n');
      while (newline >= 0) {
        consumeLine(buffer.slice(0, newline));
        buffer = buffer.slice(newline + 1);
        newline = buffer.indexOf('\n');
      }
    }
    buffer += decoder.decode();
    if (buffer.trim()) consumeLine(buffer);
  } finally {
    reader.releaseLock();
  }
  if (!finished) {
    throw new Error('点云流提前中断，请重试');
  }
  return {
    total,
    shown,
    tracksMode: resolvedTracksMode,
    sampledTracks,
    selectedTracks,
    totalTracks,
  };
}
