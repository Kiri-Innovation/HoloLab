import {afterEach, expect, test, vi} from 'vitest';
import {
  colmap4dRequestUrl,
  loadColmap4dFramePoints,
  loadColmap4dMetadata,
  loadColmap4dPayload,
  streamColmap4dPoints,
} from './colmap4dPayload';
const base = '/proxy/node/w/workflow/j/job/colmap4d/sparse/0';
afterEach(() => vi.unstubAllGlobals());
test('inserts format adapter under the same node and authoritative handle path', () => {
  expect(colmap4dRequestUrl(base, 'points')).toBe('/proxy/node/_format/colmap4d/w/workflow/j/job/colmap4d/sparse/0?part=points');
  expect(colmap4dRequestUrl(base, 'points', {stream: true, budget: 200000, chunk: 20000}))
    .toBe('/proxy/node/_format/colmap4d/w/workflow/j/job/colmap4d/sparse/0?part=points&stream=true&budget=200000&chunk=20000');
});
test('transports opaque library files without requesting/decoding source tables', async () => {
  const fetch = vi.fn(async (_url: string) => Response.json({format:'colmap4d',part:'cameras',result:{
    files:[{name:'images.bin',base64:btoa('opaque bytes')}], total:81,shown:0,image_names:['one.png'],
    estimated:true,camera_bounds:{center:[1,2,3],radius:4},next_offset:null,
  }}));
  vi.stubGlobal('fetch', fetch);
  const p = await loadColmap4dPayload(base, 'cameras', new AbortController().signal);
  expect(await p.files[0].blob.text()).toBe('opaque bytes');
  expect(p.cameraBounds?.center).toEqual([1,2,3]);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[0][0]).toContain('?part=cameras');
});
test('metadata is obtained from the format library endpoint, without frontend stat traversal', async () => {
  vi.stubGlobal('fetch',vi.fn(async()=>Response.json({format:'colmap4d',part:'metadata',result:{images_bytes:132098827,points_bytes:3149280016}})));
  expect((await loadColmap4dMetadata(base,new AbortController().signal)).images_bytes).toBe(132098827);
});
test('reports missing node dependency/endpoint and rejects mismatched responses', async () => {
  vi.stubGlobal('fetch',vi.fn(async()=>Response.json({detail:'Install hololab[preview-colmap4d]'},{status:503})));
  await expect(loadColmap4dPayload(base,'points',new AbortController().signal)).rejects.toThrow('HTTP 503');
  vi.stubGlobal('fetch',vi.fn(async()=>Response.json({format:'other',part:'points'})));
  await expect(loadColmap4dPayload(base,'points',new AbortController().signal)).rejects.toThrow('Invalid preview response');
});

test('streams NDJSON point chunks progressively and validates terminal completion', async () => {
  const enc = new TextEncoder();
  const line0 = JSON.stringify({
    format: 'colmap4d', part: 'points', chunk_index: 0, total: 10, shown: 4, chunk_shown: 4, done: false,
    files: [{name: 'points3D.bin', base64: btoa('chunk0')}],
  }) + '\n';
  const line1 = JSON.stringify({
    format: 'colmap4d', part: 'points', chunk_index: 1, total: 10, shown: 10, chunk_shown: 6, done: true,
    files: [{name: 'points3D.bin', base64: btoa('chunk1')}],
  }) + '\n';
  // Split across an arbitrary byte boundary to verify incremental line buffering.
  const combined = line0 + line1;
  const splitAt = Math.floor(line0.length / 2);
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(enc.encode(combined.slice(0, splitAt)));
      controller.enqueue(enc.encode(combined.slice(splitAt)));
      controller.close();
    },
  });
  vi.stubGlobal('fetch', vi.fn(async () => new Response(body, {headers: {'content-type': 'application/x-ndjson'}})));
  const received: Array<{idx: number; shown: number; text: string; done: boolean}> = [];
  const res = await streamColmap4dPoints(base, {
    signal: new AbortController().signal,
    onChunk: (c) => {
      received.push({idx: c.chunkIndex, shown: c.shown, text: '', done: c.done});
      void c.files[0].blob.text().then(t => { received[c.chunkIndex].text = t; });
    },
  });
  await new Promise(r => setTimeout(r, 10));
  expect(res).toEqual({total: 10, shown: 10});
  expect(received).toEqual([
    {idx: 0, shown: 4, text: 'chunk0', done: false},
    {idx: 1, shown: 10, text: 'chunk1', done: true},
  ]);
});

test('surfaces mid-stream errors and truncated streams without faking success', async () => {
  const enc = new TextEncoder();
  const errBody = new ReadableStream<Uint8Array>({
    start(c) {
      c.enqueue(enc.encode(JSON.stringify({format: 'colmap4d', part: 'points', error: 'source changed', done: true}) + '\n'));
      c.close();
    },
  });
  vi.stubGlobal('fetch', vi.fn(async () => new Response(errBody, {headers: {'content-type': 'application/x-ndjson'}})));
  await expect(streamColmap4dPoints(base, {signal: new AbortController().signal, onChunk: () => {}}))
    .rejects.toThrow('source changed');

  const truncBody = new ReadableStream<Uint8Array>({
    start(c) {
      c.enqueue(enc.encode(JSON.stringify({
        format: 'colmap4d', part: 'points', chunk_index: 0, total: 10, shown: 4, chunk_shown: 4, done: false,
        files: [{name: 'points3D.bin', base64: btoa('partial')}],
      }) + '\n'));
      c.close();
    },
  });
  vi.stubGlobal('fetch', vi.fn(async () => new Response(truncBody, {headers: {'content-type': 'application/x-ndjson'}})));
  await expect(streamColmap4dPoints(base, {signal: new AbortController().signal, onChunk: () => {}}))
    .rejects.toThrow('提前中断');
});

test('falls back cleanly when an older node returns single JSON for stream=true', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({
    format: 'colmap4d', part: 'points',
    result: {files: [{name: 'points3D.bin', base64: btoa('legacy')}], total: 5, shown: 5, image_names: [], estimated: false, camera_bounds: null, next_offset: null},
  })));
  const chunks: number[] = [];
  const res = await streamColmap4dPoints(base, {
    signal: new AbortController().signal,
    onChunk: (c) => chunks.push(c.shown),
  });
  expect(res).toEqual({total: 5, shown: 5});
  expect(chunks).toEqual([5]);
});

test('requests per-frame dense points with bounded params and surfaces HTTP 503 diagnostics', async () => {
  expect(colmap4dRequestUrl(base, 'frame', {image_ids: '150', max_points: 40000}))
    .toBe('/proxy/node/_format/colmap4d/w/workflow/j/job/colmap4d/sparse/0?part=frame&image_ids=150&max_points=40000');

  const fetchMock = vi.fn(async (_url: string) => Response.json({
    format: 'colmap4d',
    part: 'frame',
    result: {
      source: 'ray_grid_depth',
      image_ids: [150],
      total_pixels: 147456,
      sampled_pixels: 36864,
      shown: 36864,
      timed_points: 36864,
      has_time: true,
      stride: 2,
      color_source: 'images',
      files: [
        {name: 'points3D.bin', base64: btoa('pts')},
        {name: 'points_t.bin', base64: btoa('ts')},
      ],
    },
  }));
  vi.stubGlobal('fetch', fetchMock);
  const frame = await loadColmap4dFramePoints(base, {
    imageIds: [150],
    maxPoints: 40000,
    source: 'ray_grid_depth',
    signal: new AbortController().signal,
  });
  expect(frame.source).toBe('ray_grid_depth');
  expect(frame.shown).toBe(36864);
  expect(frame.stride).toBe(2);
  expect(frame.files.map(f => f.name)).toEqual(['points3D.bin', 'points_t.bin']);
  expect(frame.approxBytes).toBe(5);
  expect(fetchMock.mock.calls[0][0]).toContain('part=frame');
  expect(fetchMock.mock.calls[0][0]).toContain('image_ids=150');
  expect(fetchMock.mock.calls[0][0]).toContain('source=ray_grid_depth');

  vi.stubGlobal('fetch', vi.fn(async () => Response.json(
    {detail: 'colmap4d.ray_depth SDK is not installed on this compute node'},
    {status: 503},
  )));
  await expect(loadColmap4dFramePoints(base, {
    imageIds: [1],
    maxPoints: 40000,
    signal: new AbortController().signal,
  })).rejects.toThrow('colmap4d.ray_depth');
});
