/** HTTP/Blob bridge only. Source decoding, sampling and stat live in colmap4d.preview. */
import { colmap4dUrl } from './colmap4dUrls';

export type Colmap4dPointSource = 'points3d' | 'ray_grid_depth' | 'point_map' | 'none';

export interface ComponentSizes {
  cameras_bytes: number;
  points_bytes: number;
  images_bytes: number | null;
  points_geometry_bytes: number;
  points_time_bytes: number;
  image_size_error?: string | null;
  point_source?: Colmap4dPointSource;
  points3d_count?: number | null;
  dense_sources?: string[];
  dense_image_count?: number | null;
  dense_diagnostic?: string | null;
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
  chunk_index?: number;
  total?: number;
  shown?: number;
  chunk_shown?: number;
  done?: boolean;
  error?: string;
  files?: WireFile[];
}
export interface Colmap4dPointChunk {
  chunkIndex: number;
  total: number;
  shown: number;
  chunkShown: number;
  done: boolean;
  files: {name: string; blob: Blob}[];
}
interface WireFramePreview {
  source: 'ray_grid_depth' | 'point_map';
  image_ids: number[];
  total_pixels: number;
  sampled_pixels: number;
  shown: number;
  timed_points: number;
  has_time: boolean;
  stride: number;
  color_source: 'images' | 'partial' | 'fallback';
  files: WireFile[];
}
export interface Colmap4dFramePayload {
  source: 'ray_grid_depth' | 'point_map';
  imageIds: number[];
  totalPixels: number;
  sampledPixels: number;
  shown: number;
  timedPoints: number;
  hasTime: boolean;
  stride: number;
  colorSource: 'images' | 'partial' | 'fallback';
  files: {name: string; blob: Blob}[];
  approxBytes: number;
}
function decodeWireFiles(files: WireFile[]) {
  return files.map(file => ({
    name: file.name,
    blob: new Blob([Uint8Array.from(atob(file.base64), char => char.charCodeAt(0))]),
  }));
}
export function colmap4dRequestUrl(
  proxyUrl: string,
  part: 'metadata' | 'cameras' | 'points' | 'frame',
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
  part: 'metadata' | 'cameras' | 'points' | 'frame',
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
export async function loadColmap4dPayload(proxyUrl: string, part: 'cameras' | 'points', signal: AbortSignal, cache?: RequestCache) {
  const p = await request<WirePreview>(proxyUrl, part, signal, cache);
  return {
    files: decodeWireFiles(p.files),
    total: p.total, shown: p.shown, imageNames: p.image_names, estimated: p.estimated,
    cameraBounds: p.camera_bounds, nextOffset: p.next_offset,
  };
}
export async function loadColmap4dFramePoints(
  proxyUrl: string,
  options: {
    imageIds: readonly number[];
    maxPoints: number;
    stride?: number;
    source?: 'auto' | 'ray_grid_depth' | 'point_map';
    signal: AbortSignal;
    cache?: RequestCache;
  },
): Promise<Colmap4dFramePayload> {
  const {imageIds, maxPoints, stride, source = 'auto', signal, cache} = options;
  if (imageIds.length === 0) throw new Error('imageIds must not be empty');
  const p = await request<WireFramePreview>(proxyUrl, 'frame', signal, cache, {
    image_ids: imageIds.join(','),
    max_points: maxPoints,
    stride,
    source: source === 'auto' ? undefined : source,
  });
  const files = decodeWireFiles(p.files);
  const approxBytes = files.reduce((sum, f) => sum + f.blob.size, 0);
  return {
    source: p.source,
    imageIds: p.image_ids,
    totalPixels: p.total_pixels,
    sampledPixels: p.sampled_pixels,
    shown: p.shown,
    timedPoints: p.timed_points,
    hasTime: Boolean(p.has_time),
    stride: p.stride,
    colorSource: p.color_source,
    files,
    approxBytes,
  };
}
export async function streamColmap4dPoints(
  proxyUrl: string,
  options: {
    signal: AbortSignal;
    cache?: RequestCache;
    budget?: number;
    chunk?: number;
    onChunk: (chunk: Colmap4dPointChunk) => void;
  },
): Promise<{total: number; shown: number}> {
  const {signal, cache, budget = 200_000, chunk = 20_000, onChunk} = options;
  const url = colmap4dRequestUrl(proxyUrl, 'points', {stream: true, budget, chunk});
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
    const done = Boolean(msg.done);
    if (done) finished = true;
    onChunk({
      chunkIndex: msg.chunk_index ?? 0,
      total,
      shown,
      chunkShown: msg.chunk_shown ?? 0,
      done,
      files: decodeWireFiles(msg.files),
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
  return {total, shown};
}
