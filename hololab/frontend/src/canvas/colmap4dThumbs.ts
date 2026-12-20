import { imagePath } from './colmap4dResources';

/** Match Colmap3DPreview's 256px long edge (ColmapUtil downscales unselected frustums to 96px). */
export const COLMAP4D_THUMB_LONG_EDGE = 256;
/** Small datasets load all thumbnails eagerly (still sorted by current time window). */
export const COLMAP4D_EAGER_THUMB_LIMIT = 120;
/** Max thumbnails loaded per active time-window position on large 4D datasets (closest to currentNs). */
export const COLMAP4D_WINDOW_THUMB_CAP = 80;
/** Bounded prefetch halo beyond the active time window when the window itself is sparse. */
export const COLMAP4D_HALO_PREFETCH_CAP = 32;

export interface TimedImageItem {
  name: string;
  /** All timestamps (ns) referencing this image name; empty if timeless. */
  timesNs: number[];
}

export interface TimedImageRecord {
  id: number;
  name: string;
  /** Exact timestamp in ns from times.{bin,txt}, or null when timeless. */
  tNs: number | null;
}

export interface TimeWindowState {
  hasTime: boolean;
  minNs: number;
  maxNs: number;
  currentNs: number;
  sigmaNs: number;
}

/** Build a node `/_thumb/` URL for a COLMAP4D image; never returns the original image URL. */
export function colmap4dThumbUrl(
  imagesBaseUrl: string,
  imageName: string,
  longEdge = COLMAP4D_THUMB_LONG_EDGE,
): string {
  const cleanBase = imagesBaseUrl.replace(/\/$/, '');
  const match = /^(\/proxy\/[^/]+)\/(.+)$/.exec(cleanBase);
  if (!match) throw new Error('Expected proxy images base URL');
  const safeRel = imagePath(imageName);
  return `${match[1]}/_thumb/${longEdge}x${longEdge}/${match[2]}/${safeRel}?at=0&unpadded=true`;
}

function parseTimesBinary(buffer: ArrayBuffer): Map<number, number> {
  const out = new Map<number, number>();
  if (buffer.byteLength < 8) return out;
  const view = new DataView(buffer);
  const count = Number(view.getBigUint64(0, true));
  const maxRecords = Math.floor((buffer.byteLength - 8) / 12);
  const n = Math.min(count, maxRecords);
  for (let i = 0; i < n; i++) {
    const off = 8 + i * 12;
    const id = view.getUint32(off, true);
    const tNs = Number(view.getBigInt64(off + 4, true));
    if (Number.isFinite(tNs)) out.set(id, tNs);
  }
  return out;
}

function parseTimesText(text: string): Map<number, number> {
  const out = new Map<number, number>();
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith('#')) continue;
    const parts = line.split(/\s+/);
    if (parts.length < 2) continue;
    const id = Number(parts[0]);
    const tNs = Number(parts[1]);
    if (Number.isFinite(id) && Number.isFinite(tNs)) out.set(id, tNs);
  }
  return out;
}

function parseImageIdsBinary(buffer: ArrayBuffer): Array<{id: number; name: string}> {
  const out: Array<{id: number; name: string}> = [];
  if (buffer.byteLength < 8) return out;
  const view = new DataView(buffer);
  const bytes = new Uint8Array(buffer);
  const decoder = new TextDecoder();
  const count = Number(view.getBigUint64(0, true));
  let offset = 8;
  for (let i = 0; i < count; i++) {
    if (offset + 64 >= bytes.length) break;
    const id = view.getUint32(offset, true);
    const start = offset + 64;
    const end = bytes.indexOf(0, start);
    if (end < 0 || end + 9 > bytes.length) break;
    const name = decoder.decode(bytes.subarray(start, end));
    const observations = Number(view.getBigUint64(end + 1, true));
    offset = end + 9 + observations * 24;
    if (name) out.push({id, name});
  }
  return out;
}

function parseImageIdsText(text: string): Array<{id: number; name: string}> {
  const out: Array<{id: number; name: string}> = [];
  let row = 0;
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith('#')) continue;
    if ((row & 1) === 0) {
      const parts = line.split(/\s+/);
      if (parts.length >= 10) {
        const id = Number(parts[0]);
        const name = parts.slice(9).join(' ');
        if (Number.isFinite(id) && name) out.push({id, name});
      }
    }
    row++;
  }
  return out;
}

/** Extract unique image names and per-image IDs joined with their timestamps + default initial time window. */
export async function extractTimedImages(
  files: ReadonlyArray<{name: string; blob: Blob}>,
  fallbackNames: readonly string[],
): Promise<{items: TimedImageItem[]; records: TimedImageRecord[]; initialWindow: TimeWindowState | null}> {
  const imagesFile = files.find(f => f.name.toLowerCase() === 'images.bin')
    ?? files.find(f => f.name.toLowerCase() === 'images.txt');
  const timesFile = files.find(f => f.name.toLowerCase() === 'times.bin')
    ?? files.find(f => f.name.toLowerCase() === 'times.txt');

  const timesById = timesFile
    ? (timesFile.name.toLowerCase().endsWith('.bin')
        ? parseTimesBinary(await timesFile.blob.arrayBuffer())
        : parseTimesText(await timesFile.blob.text()))
    : new Map<number, number>();

  const entries = imagesFile
    ? (imagesFile.name.toLowerCase().endsWith('.bin')
        ? parseImageIdsBinary(await imagesFile.blob.arrayBuffer())
        : parseImageIdsText(await imagesFile.blob.text()))
    : fallbackNames.map((name, idx) => ({id: idx + 1, name}));

  const byName = new Map<string, number[]>();
  const records: TimedImageRecord[] = [];
  let minNs = Infinity;
  let maxNs = -Infinity;
  for (const entry of entries) {
    let list = byName.get(entry.name);
    if (!list) {
      list = [];
      byName.set(entry.name, list);
    }
    const tNs = timesById.get(entry.id);
    if (tNs !== undefined && Number.isFinite(tNs)) {
      list.push(tNs);
      records.push({id: entry.id, name: entry.name, tNs});
      if (tNs < minNs) minNs = tNs;
      if (tNs > maxNs) maxNs = tNs;
    } else {
      records.push({id: entry.id, name: entry.name, tNs: null});
    }
  }
  for (const name of fallbackNames) {
    if (!byName.has(name)) byName.set(name, []);
  }

  const items: TimedImageItem[] = [];
  for (const [name, timesNs] of byName) items.push({name, timesNs});

  const hasTime = Number.isFinite(minNs) && Number.isFinite(maxNs);
  const initialWindow: TimeWindowState | null = hasTime
    ? {
        hasTime: true,
        minNs,
        maxNs,
        currentNs: minNs,
        // Mirrors ColmapUtil default sigmaFrac = 0.1 of span.
        sigmaNs: Math.max(0, maxNs - minNs) * 0.1,
      }
    : null;

  return {items, records, initialWindow};
}

function minDistanceToCurrent(item: TimedImageItem, currentNs: number): number {
  if (item.timesNs.length === 0) return 0;
  let best = Infinity;
  for (const t of item.timesNs) {
    const d = Math.abs(t - currentNs);
    if (d < best) best = d;
  }
  return best;
}

/**
 * Select the next thumbnail names to fetch for the active time window.
 *
 * - Small or timeless datasets prioritize the active window and fill the rest.
 * - Large timed datasets (> 120 images) fetch ONLY the active window plus a bounded
 *   nearby halo, avoiding thousands of eager thumbnail requests on startup.
 */
export function selectThumbnailTargets(
  items: readonly TimedImageItem[],
  loaded: ReadonlySet<string>,
  skipped: ReadonlySet<string>,
  inFlight: ReadonlySet<string>,
  windowState: TimeWindowState | null,
): {inWindowTotal: number; inWindowDone: number; queue: string[]} {
  const hasTime = Boolean(windowState?.hasTime);
  const currentNs = windowState?.currentNs ?? 0;
  const sigmaNs = windowState?.sigmaNs ?? 0;
  const eagerAll = !hasTime || items.length <= COLMAP4D_EAGER_THUMB_LIMIT;

  const inWindowAll: Array<{name: string; dist: number}> = [];
  const haloPending: Array<{name: string; dist: number}> = [];

  for (const item of items) {
    const dist = hasTime ? minDistanceToCurrent(item, currentNs) : 0;
    const isInWindow = !hasTime || item.timesNs.length === 0 || dist <= sigmaNs;
    if (isInWindow) {
      inWindowAll.push({name: item.name, dist});
    } else if (
      !loaded.has(item.name) &&
      !skipped.has(item.name) &&
      !inFlight.has(item.name) &&
      (eagerAll || dist <= Math.max(sigmaNs * 2, 1))
    ) {
      haloPending.push({name: item.name, dist});
    }
  }

  inWindowAll.sort((a, b) => a.dist - b.dist);
  const windowScope = eagerAll ? inWindowAll : inWindowAll.slice(0, COLMAP4D_WINDOW_THUMB_CAP);

  let inWindowDone = 0;
  const inWindowPending: string[] = [];
  for (const entry of windowScope) {
    if (loaded.has(entry.name) || skipped.has(entry.name)) {
      inWindowDone++;
    } else if (!inFlight.has(entry.name)) {
      inWindowPending.push(entry.name);
    }
  }

  haloPending.sort((a, b) => a.dist - b.dist);
  const haloCap = !eagerAll && windowScope.length >= COLMAP4D_WINDOW_THUMB_CAP ? 0 : COLMAP4D_HALO_PREFETCH_CAP;
  const haloSlice = eagerAll ? haloPending : haloPending.slice(0, haloCap);
  return {
    inWindowTotal: windowScope.length,
    inWindowDone,
    queue: [...inWindowPending, ...haloSlice.map(x => x.name)],
  };
}
