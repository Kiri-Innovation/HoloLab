import type { TimedImageRecord, TimeWindowState } from './colmap4dThumbs';

/** Coarse interactive target while scrubbing (~36.9k pts on 512x288 at stride=2). */
export const DENSE_COARSE_MAX_POINTS = 40_000;
/** High-density settled target (~147.5k full native resolution on 512x288 at stride=1). */
export const DENSE_FINE_MAX_POINTS = 150_000;
/** Bounded representative views for timeless dense models (never fabricates sync). */
export const DENSE_TIMELESS_MAX_VIEWS = 8;
/** Matches backend _MAX_FRAME_IMAGE_IDS cap for huge synchronized rigs. */
export const DENSE_MAX_GROUP_IMAGES = 32;
/** Bounded client LRU cache limits (entries + total bytes). */
export const DENSE_CACHE_MAX_ENTRIES = 24;
export const DENSE_CACHE_MAX_BYTES = 48 * 1024 * 1024;
/** Settle delay before upgrading active coarse frame to full native resolution. */
export const DENSE_FINE_SETTLE_MS = 180;

export interface DenseTimestampGroup {
  tNs: number;
  imageIds: number[];
}

export interface DenseTimelineIndex {
  hasTime: boolean;
  groups: DenseTimestampGroup[];
  timelessImageIds: number[];
  totalImages: number;
}

export interface DenseFrameTarget {
  groupIndex: number;
  tNs: number | null;
  imageIds: number[];
  /** True when tNs lies within [currentNs - sigmaNs, currentNs + sigmaNs] (or timeless). */
  withinWindow: boolean;
  key: string;
}

function capEvenly(ids: readonly number[], maxCount: number): number[] {
  if (ids.length <= maxCount) return [...ids];
  const out: number[] = [];
  for (let i = 0; i < maxCount; i++) {
    const idx = Math.floor((i * (ids.length - 1)) / Math.max(1, maxCount - 1));
    out.push(ids[idx]);
  }
  return out;
}

/**
 * Group registered COLMAP images by exact real timestamp (never fabricating timestamps
 * or merging unsynchronized timestamps). Timeless models stay timeless and select a
 * bounded evenly-spaced subset of views.
 */
export function buildDenseTimelineIndex(records: readonly TimedImageRecord[]): DenseTimelineIndex {
  const byExactTime = new Map<number, number[]>();
  const allIds: number[] = [];

  for (const rec of records) {
    if (!Number.isInteger(rec.id) || rec.id < 0) continue;
    allIds.push(rec.id);
    if (rec.tNs !== null && Number.isFinite(rec.tNs)) {
      let list = byExactTime.get(rec.tNs);
      if (!list) {
        list = [];
        byExactTime.set(rec.tNs, list);
      }
      list.push(rec.id);
    }
  }

  if (byExactTime.size > 0) {
    const sortedTimes = [...byExactTime.keys()].sort((a, b) => a - b);
    const groups: DenseTimestampGroup[] = sortedTimes.map(tNs => {
      const uniqueSorted = [...new Set(byExactTime.get(tNs)!)].sort((a, b) => a - b);
      return {tNs, imageIds: capEvenly(uniqueSorted, DENSE_MAX_GROUP_IMAGES)};
    });
    return {
      hasTime: true,
      groups,
      timelessImageIds: [],
      totalImages: allIds.length,
    };
  }

  const uniqueAll = [...new Set(allIds)].sort((a, b) => a - b);
  return {
    hasTime: false,
    groups: [],
    timelessImageIds: capEvenly(uniqueAll, DENSE_TIMELESS_MAX_VIEWS),
    totalImages: uniqueAll.length,
  };
}

/**
 * Resolve the active timeline window to the single nearest real timestamp group.
 * Tie-breaks deterministically toward the earlier timestamp on exact midpoints.
 */
export function selectDenseFrameTarget(
  index: DenseTimelineIndex,
  windowState: TimeWindowState | null,
): DenseFrameTarget | null {
  if (!index.hasTime) {
    if (index.timelessImageIds.length === 0) return null;
    return {
      groupIndex: 0,
      tNs: null,
      imageIds: index.timelessImageIds,
      withinWindow: true,
      key: `timeless:${index.timelessImageIds.join(',')}`,
    };
  }

  const {groups} = index;
  if (groups.length === 0) return null;

  const currentNs = windowState?.hasTime ? windowState.currentNs : groups[0].tNs;
  const sigmaNs = windowState?.hasTime ? Math.max(0, windowState.sigmaNs) : Infinity;

  // Binary search for insertion index where groups[lo].tNs >= currentNs.
  let lo = 0;
  let hi = groups.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (groups[mid].tNs < currentNs) lo = mid + 1;
    else hi = mid;
  }

  let bestIdx = lo;
  if (lo > 0) {
    const distLeft = Math.abs(currentNs - groups[lo - 1].tNs);
    const distRight = Math.abs(groups[lo].tNs - currentNs);
    if (distLeft <= distRight) bestIdx = lo - 1;
  }

  const chosen = groups[bestIdx];
  const withinWindow = !Number.isFinite(sigmaNs) || Math.abs(chosen.tNs - currentNs) <= sigmaNs;
  return {
    groupIndex: bestIdx,
    tNs: chosen.tNs,
    imageIds: chosen.imageIds,
    withinWindow,
    key: `t:${chosen.tNs}:${chosen.imageIds.join(',')}`,
  };
}

/**
 * Prepare files for ColmapUtil's `colmap-append-points` message.
 * When `withinWindow` is true, forwards real `points_t.bin` verbatim.
 * When the user narrows sigma below half a frame interval and lands in an
 * inter-frame gap (`withinWindow === false`), omits `points_t.bin` ONLY in the
 * iframe display message so the nearest real frame is not clipped blank.
 */
export function prepareViewerFrameFiles(
  files: ReadonlyArray<{name: string; blob: Blob}>,
  withinWindow: boolean,
): Array<{name: string; blob: Blob}> {
  if (withinWindow) return [...files];
  return files.filter(f => f.name.toLowerCase() !== 'points_t.bin' && f.name.toLowerCase() !== 'points_t.txt');
}

interface LruEntry<T> {
  value: T;
  bytes: number;
}

/** Strictly bounded LRU cache enforced by both entry count and byte size. */
export class DenseFrameLruCache<T> {
  private readonly map = new Map<string, LruEntry<T>>();
  private totalBytes = 0;

  constructor(
    private readonly maxEntries = DENSE_CACHE_MAX_ENTRIES,
    private readonly maxBytes = DENSE_CACHE_MAX_BYTES,
  ) {}

  get(key: string): T | undefined {
    const entry = this.map.get(key);
    if (!entry) return undefined;
    // Refresh recency.
    this.map.delete(key);
    this.map.set(key, entry);
    return entry.value;
  }

  set(key: string, value: T, bytes: number): void {
    const safeBytes = Math.max(0, Math.floor(bytes));
    if (safeBytes > this.maxBytes || this.maxEntries < 1) return;
    const prev = this.map.get(key);
    if (prev) {
      this.totalBytes -= prev.bytes;
      this.map.delete(key);
    }
    this.map.set(key, {value, bytes: safeBytes});
    this.totalBytes += safeBytes;
    this.evict();
  }

  clear(): void {
    this.map.clear();
    this.totalBytes = 0;
  }

  get size(): number {
    return this.map.size;
  }

  get bytes(): number {
    return this.totalBytes;
  }

  private evict(): void {
    while (this.map.size > this.maxEntries || this.totalBytes > this.maxBytes) {
      const oldestKey = this.map.keys().next().value;
      if (oldestKey === undefined) break;
      const oldest = this.map.get(oldestKey);
      this.map.delete(oldestKey);
      if (oldest) this.totalBytes -= oldest.bytes;
    }
  }
}
