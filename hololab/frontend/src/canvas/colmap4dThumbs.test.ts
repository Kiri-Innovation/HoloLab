import { expect, test } from 'vitest';
import {
  COLMAP4D_HALO_PREFETCH_CAP,
  COLMAP4D_WINDOW_THUMB_CAP,
  colmap4dThumbUrl,
  extractTimedImages,
  selectThumbnailTargets,
  type TimedImageItem,
} from './colmap4dThumbs';

test('colmap4dThumbUrl always targets /_thumb/ with unpadded aspect preservation and rejects traversal', () => {
  expect(colmap4dThumbUrl('/proxy/node1/w/wf/j/job/colmap4d/images', 'p_0001.png/000001.png'))
    .toBe('/proxy/node1/_thumb/256x256/w/wf/j/job/colmap4d/images/p_0001.png/000001.png?at=0&unpadded=true');
  expect(colmap4dThumbUrl('/proxy/node1/w/wf/images/', 'cam 1/a #b.jpg'))
    .toBe('/proxy/node1/_thumb/256x256/w/wf/images/cam%201/a%20%23b.jpg?at=0&unpadded=true');
  expect(() => colmap4dThumbUrl('/proxy/node1/w/wf/images', '../secret.png')).toThrow('Unsafe');
});

test('extractTimedImages parses binary images.bin + times.bin and computes initial window', async () => {
  const enc = new TextEncoder();
  const names = ['f0.png', 'f1.png'];
  const imgBuf = new ArrayBuffer(8 + names.reduce((a, n) => a + 64 + n.length + 1 + 8, 0));
  const imgView = new DataView(imgBuf);
  const imgBytes = new Uint8Array(imgBuf);
  imgView.setBigUint64(0, 2n, true);
  let off = 8;
  for (let i = 0; i < names.length; i++) {
    imgView.setUint32(off, i + 1, true);
    const nb = enc.encode(names[i]);
    imgBytes.set(nb, off + 64);
    imgBytes[off + 64 + nb.length] = 0;
    imgView.setBigUint64(off + 64 + nb.length + 1, 0n, true);
    off += 64 + nb.length + 1 + 8;
  }
  const timeBuf = new ArrayBuffer(8 + 2 * 12);
  const timeView = new DataView(timeBuf);
  timeView.setBigUint64(0, 2n, true);
  timeView.setUint32(8, 1, true);
  timeView.setBigInt64(12, 1_000_000_000n, true);
  timeView.setUint32(20, 2, true);
  timeView.setBigInt64(24, 11_000_000_000n, true);

  const {items, initialWindow} = await extractTimedImages(
    [
      {name: 'images.bin', blob: new Blob([imgBuf])},
      {name: 'times.bin', blob: new Blob([timeBuf])},
    ],
    names,
  );
  expect(items).toEqual([
    {name: 'f0.png', timesNs: [1_000_000_000]},
    {name: 'f1.png', timesNs: [11_000_000_000]},
  ]);
  expect(initialWindow).toEqual({
    hasTime: true,
    minNs: 1_000_000_000,
    maxNs: 11_000_000_000,
    currentNs: 1_000_000_000,
    sigmaNs: 1_000_000_000,
  });
});

test('selectThumbnailTargets caps large 4D sequences to active time window + bounded halo and reprioritizes on scrub', () => {
  // 500 images across 50 frames (10 cameras per frame, t = 0..49s).
  const items: TimedImageItem[] = [];
  for (let f = 0; f < 50; f++) {
    for (let c = 0; c < 10; c++) {
      items.push({name: `f${f}/c${c}.png`, timesNs: [f * 1e9]});
    }
  }
  const loaded = new Set<string>();
  const skipped = new Set<string>();
  const inFlight = new Set<string>();
  // Window centered at t=0 with sigma=4.9s => frames 0..4 in window (50 images), halo up to 9.8s capped at 48.
  const plan0 = selectThumbnailTargets(items, loaded, skipped, inFlight, {
    hasTime: true, minNs: 0, maxNs: 49e9, currentNs: 0, sigmaNs: 4.9e9,
  });
  expect(plan0.inWindowTotal).toBe(50);
  expect(plan0.inWindowDone).toBe(0);
  expect(plan0.queue.length).toBe(50 + COLMAP4D_HALO_PREFETCH_CAP);
  // Closest frame (f0) must be queued first.
  expect(plan0.queue.slice(0, 10).every(n => n.startsWith('f0/'))).toBe(true);
  // Far frames (e.g. f40) must NOT be eagerly fetched.
  expect(plan0.queue.some(n => n.startsWith('f40/'))).toBe(false);

  // Scrubbing to t=40s immediately prioritizes f40 without fetching distant frames.
  const plan40 = selectThumbnailTargets(items, loaded, skipped, inFlight, {
    hasTime: true, minNs: 0, maxNs: 49e9, currentNs: 40e9, sigmaNs: 2e9,
  });
  expect(plan40.queue.slice(0, 10).every(n => n.startsWith('f40/'))).toBe(true);
  expect(plan40.queue.some(n => n.startsWith('f0/'))).toBe(false);

  // Dense multi-cam window (> 80 cameras inside window) caps to closest 80 and skips out-of-window halo.
  const dense: TimedImageItem[] = [];
  for (let f = 0; f < 50; f++) {
    for (let c = 0; c < 80; c++) {
      dense.push({name: `f${f}/c${c}.png`, timesNs: [f * 1e9]});
    }
  }
  const densePlan = selectThumbnailTargets(dense, loaded, skipped, inFlight, {
    hasTime: true, minNs: 0, maxNs: 49e9, currentNs: 0, sigmaNs: 4.9e9,
  });
  expect(densePlan.inWindowTotal).toBe(COLMAP4D_WINDOW_THUMB_CAP);
  expect(densePlan.queue.length).toBe(COLMAP4D_WINDOW_THUMB_CAP);
  expect(densePlan.queue.every(n => n.startsWith('f0/'))).toBe(true);
});
