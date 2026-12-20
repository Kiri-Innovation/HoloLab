import { expect, test } from 'vitest';
import {
  buildDenseTimelineIndex,
  DENSE_TIMELESS_MAX_VIEWS,
  DenseFrameLruCache,
  prepareViewerFrameFiles,
  selectDenseFrameTarget,
} from './colmap4dDenseFrames';
import type { TimedImageRecord } from './colmap4dThumbs';

test('groups 300-frame monocular sequence by exact real timestamps and selects first/middle/last & inter-frame', () => {
  // Mirrors real 300-frame Pi4 figure-skating timeline: t_ns = 0, 80ms, ..., 23.92s.
  const records: TimedImageRecord[] = Array.from({length: 300}, (_, i) => ({
    id: i + 1,
    name: `f${String(i).padStart(6, '0')}_i${String(i + 1).padStart(6, '0')}.png`,
    tNs: i * 80_000_000,
  }));
  const index = buildDenseTimelineIndex(records);
  expect(index.hasTime).toBe(true);
  expect(index.groups.length).toBe(300);

  // First frame (t = 0)
  const first = selectDenseFrameTarget(index, {
    hasTime: true, minNs: 0, maxNs: 23_920_000_000, currentNs: 0, sigmaNs: 2_392_000_000,
  });
  expect(first?.imageIds).toEqual([1]);
  expect(first?.tNs).toBe(0);
  expect(first?.withinWindow).toBe(true);

  // Middle frame (t = 11.92s -> image_id 150)
  const mid = selectDenseFrameTarget(index, {
    hasTime: true, minNs: 0, maxNs: 23_920_000_000, currentNs: 149 * 80_000_000, sigmaNs: 2_392_000_000,
  });
  expect(mid?.imageIds).toEqual([150]);
  expect(mid?.tNs).toBe(11_920_000_000);
  expect(mid?.withinWindow).toBe(true);

  // Last frame (t = 23.92s -> image_id 300)
  const last = selectDenseFrameTarget(index, {
    hasTime: true, minNs: 0, maxNs: 23_920_000_000, currentNs: 299 * 80_000_000, sigmaNs: 2_392_000_000,
  });
  expect(last?.imageIds).toEqual([300]);
  expect(last?.tNs).toBe(23_920_000_000);
  expect(last?.withinWindow).toBe(true);

  // Exact inter-frame midpoint (11.96s between 11.92s and 12.00s): deterministic tie-break to earlier frame 150.
  const interMidWide = selectDenseFrameTarget(index, {
    hasTime: true, minNs: 0, maxNs: 23_920_000_000, currentNs: 11_960_000_000, sigmaNs: 2_392_000_000,
  });
  expect(interMidWide?.imageIds).toEqual([150]);
  expect(interMidWide?.withinWindow).toBe(true);

  // Narrow sigma (0ms) at inter-frame gap (11.96s): still selects real frame 150, marks withinWindow=false.
  const interMidNarrow = selectDenseFrameTarget(index, {
    hasTime: true, minNs: 0, maxNs: 23_920_000_000, currentNs: 11_960_000_000, sigmaNs: 0,
  });
  expect(interMidNarrow?.imageIds).toEqual([150]);
  expect(interMidNarrow?.withinWindow).toBe(false);

  // Closer to frame 151 (11.98s vs 12.00s) -> selects 151.
  const interRight = selectDenseFrameTarget(index, {
    hasTime: true, minNs: 0, maxNs: 23_920_000_000, currentNs: 11_980_000_000, sigmaNs: 100_000_000,
  });
  expect(interRight?.imageIds).toEqual([151]);
  expect(interRight?.tNs).toBe(12_000_000_000);
});

test('groups synchronized multi-cam views with exact same tNs without fabricating sync for distinct timestamps', () => {
  const records: TimedImageRecord[] = [
    {id: 1, name: 'cam0_t0.png', tNs: 1_000},
    {id: 2, name: 'cam1_t0.png', tNs: 1_000},
    {id: 3, name: 'cam2_t1.png', tNs: 1_005}, // unsynchronized 5ns offset -> MUST stay separate!
  ];
  const index = buildDenseTimelineIndex(records);
  expect(index.groups).toEqual([
    {tNs: 1_000, imageIds: [1, 2]},
    {tNs: 1_005, imageIds: [3]},
  ]);
});

test('timeless models do not fabricate timestamps and stay bounded to keyframe subset', () => {
  const records: TimedImageRecord[] = Array.from({length: 300}, (_, i) => ({
    id: i + 1,
    name: `img_${i + 1}.png`,
    tNs: null,
  }));
  const index = buildDenseTimelineIndex(records);
  expect(index.hasTime).toBe(false);
  expect(index.groups).toEqual([]);
  expect(index.timelessImageIds.length).toBe(DENSE_TIMELESS_MAX_VIEWS);
  expect(index.timelessImageIds[0]).toBe(1);
  expect(index.timelessImageIds[index.timelessImageIds.length - 1]).toBe(300);

  const target = selectDenseFrameTarget(index, null);
  expect(target?.tNs).toBeNull();
  expect(target?.withinWindow).toBe(true);
  expect(target?.imageIds.length).toBe(DENSE_TIMELESS_MAX_VIEWS);
});

test('prepareViewerFrameFiles preserves points_t.bin inside window and omits only in narrow inter-frame gap', () => {
  const files = [
    {name: 'points3D.bin', blob: new Blob(['pts'])},
    {name: 'points_t.bin', blob: new Blob(['times'])},
  ];
  expect(prepareViewerFrameFiles(files, true).map(f => f.name)).toEqual(['points3D.bin', 'points_t.bin']);
  expect(prepareViewerFrameFiles(files, false).map(f => f.name)).toEqual(['points3D.bin']);
});

test('DenseFrameLruCache enforces both entry and byte caps with LRU eviction', () => {
  const cache = new DenseFrameLruCache<string>(3, 100);
  cache.set('a', 'A', 40);
  cache.set('b', 'B', 40);
  expect(cache.get('a')).toBe('A'); // a becomes most recent
  cache.set('c', 'C', 40); // total 120 > 100 -> evicts 'b'
  expect(cache.get('b')).toBeUndefined();
  expect(cache.get('a')).toBe('A');
  expect(cache.get('c')).toBe('C');
  expect(cache.bytes).toBe(80);

  // Oversized item is skipped without corrupting existing entries.
  cache.set('huge', 'HUGE', 150);
  expect(cache.get('huge')).toBeUndefined();
  expect(cache.size).toBe(2);

  cache.clear();
  expect(cache.size).toBe(0);
  expect(cache.bytes).toBe(0);
});
