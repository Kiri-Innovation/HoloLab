import {afterEach, expect, test, vi} from 'vitest';
import {
  DEFAULT_MAX_TRACKS,
  colmap4dRequestUrl,
  loadColmap4dMetadata,
  loadColmap4dPayload,
  loadColmap4dTracks,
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

test('reads unified point_map metadata capabilities and streams point_map chunks with standard budget', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({
    format: 'colmap4d',
    part: 'metadata',
    result: {
      cameras_bytes: 100,
      points_bytes: 8,
      images_bytes: 32000,
      points_geometry_bytes: 8,
      points_time_bytes: 0,
      point_source: 'point_map',
      points3d_count: 0,
      dense_sources: ['point_map'],
      dense_image_count: 300,
      dense_total_pixels: 44236800,
      dense_source_format: 'unified_v2',
      dense_fields: ['R', 'G', 'B', 'D'],
      dense_diagnostic: null,
    },
  })));
  const meta = await loadColmap4dMetadata(base, new AbortController().signal);
  expect(meta.point_source).toBe('point_map');
  expect(meta.dense_image_count).toBe(300);
  expect(meta.dense_total_pixels).toBe(44236800);

  const lines = [
    JSON.stringify({
      format: 'colmap4d',
      part: 'points',
      point_source: 'point_map',
      chunk_index: 0,
      total: 44236800,
      shown: 10000,
      chunk_shown: 10000,
      done: false,
      files: [
        {name: 'points3D.bin', base64: btoa('chunk0')},
        {name: 'points_t.bin', base64: btoa('t0')},
      ],
    }),
    JSON.stringify({
      format: 'colmap4d',
      part: 'points',
      point_source: 'point_map',
      chunk_index: 1,
      total: 44236800,
      shown: 200000,
      chunk_shown: 190000,
      done: true,
      files: [
        {name: 'points3D.bin', base64: btoa('chunk1')},
        {name: 'points_t.bin', base64: btoa('t1')},
      ],
    }),
  ].join('\n') + '\n';
  vi.stubGlobal('fetch', vi.fn(async () => new Response(lines, {
    status: 200,
    headers: {'content-type': 'application/x-ndjson'},
  })));
  const seen: number[] = [];
  const res = await streamColmap4dPoints(base, {
    signal: new AbortController().signal,
    onChunk: chunk => seen.push(chunk.shown),
  });
  expect(res).toEqual({total: 44236800, shown: 200000});
  expect(seen).toEqual([10000, 200000]);
});

test('loads authoritative colmap4d tracks payload via part=tracks', async () => {
  expect(colmap4dRequestUrl(base, 'tracks', {budget: 200000}))
    .toBe('/proxy/node/_format/colmap4d/w/workflow/j/job/colmap4d/sparse/0?part=tracks&budget=200000');
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({
    format: 'colmap4d',
    part: 'tracks',
    result: {
      files: [{name: 'tracks_preview.bin', base64: btoa('C4TP0001')}],
      total_tracks: 1273,
      shown_tracks: 1273,
      total_vertices: 192995,
      shown_vertices: 192923,
      segment_run_count: 1406,
      gap_threshold_ns: 35271159,
      broken_gap_count: 205,
      missing_point_refs: 0,
      untimed_skipped: 0,
      sampled: false,
    },
  })));
  const tracks = await loadColmap4dTracks(base, new AbortController().signal, undefined, 200000);
  expect(tracks.totalTracks).toBe(1273);
  expect(tracks.shownTracks).toBe(1273);
  expect(tracks.segmentRunCount).toBe(1406);
  expect(tracks.brokenGapCount).toBe(205);
  expect(tracks.sampled).toBe(false);
  expect(await tracks.files[0].blob.text()).toBe('C4TP0001');
});

test('loads sampled (1000) and full raw binary tracks and rejects truncated/sampled full responses honestly', async () => {
  expect(DEFAULT_MAX_TRACKS).toBe(1000);

  function makeTracksHeader(flags: number, totalTracks: number, shownTracks: number) {
    const buf = new ArrayBuffer(56);
    const view = new DataView(buf);
    const magic = 'C4TP0001';
    for (let i = 0; i < 8; i++) view.setUint8(i, magic.charCodeAt(i));
    view.setUint32(8, flags, true);
    view.setUint32(12, totalTracks, true);
    view.setUint32(16, shownTracks, true);
    view.setUint32(20, 0, true);
    return buf;
  }

  // Sampled raw binary request
  const fetchSampled = vi.fn(async (url: string) => {
    expect(url).toBe(
      '/proxy/node/_format/colmap4d/w/workflow/j/job/colmap4d/sparse/0?part=tracks&tracks_mode=sampled&max_tracks=1000&raw=true',
    );
    return new Response(makeTracksHeader(1, 16430, 1000), {
      headers: {
        'content-type': 'application/octet-stream',
        'x-hololab-tracks-mode': 'sampled',
        'x-hololab-tracks-sampled': 'true',
      },
    });
  });
  vi.stubGlobal('fetch', fetchSampled);
  const s = await loadColmap4dTracks(base, new AbortController().signal, undefined, {mode: 'sampled'});
  expect(s.mode).toBe('sampled');
  expect(s.sampled).toBe(true);
  expect(s.shownTracks).toBe(1000);
  expect(s.totalTracks).toBe(16430);

  // Full raw binary request
  const fetchAll = vi.fn(async (url: string) => {
    expect(url).toBe(
      '/proxy/node/_format/colmap4d/w/workflow/j/job/colmap4d/sparse/0?part=tracks&tracks_mode=all&raw=true',
    );
    return new Response(makeTracksHeader(0, 16430, 16428), {
      headers: {
        'content-type': 'application/octet-stream',
        'x-hololab-tracks-mode': 'all',
        'x-hololab-tracks-sampled': 'false',
      },
    });
  });
  vi.stubGlobal('fetch', fetchAll);
  const f = await loadColmap4dTracks(base, new AbortController().signal, undefined, {mode: 'all'});
  expect(f.mode).toBe('all');
  expect(f.sampled).toBe(false);
  expect(f.shownTracks).toBe(16428);
  expect(f.totalTracks).toBe(16430);

  // Older node returning sampled JSON when full was requested MUST reject (never claim full!)
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({
    format: 'colmap4d',
    part: 'tracks',
    result: {
      files: [{name: 'tracks_preview.bin', base64: btoa('C4TP0001')}],
      total_tracks: 16430,
      shown_tracks: 3440,
      segment_run_count: 3440,
      total_vertices: 474997,
      shown_vertices: 199897,
      gap_threshold_ns: 49968000,
      broken_gap_count: 0,
      sampled: true,
    },
  })));
  await expect(loadColmap4dTracks(base, new AbortController().signal, undefined, {mode: 'all'}))
    .rejects.toThrow('抽样');
});

test('streams track-first sampled and full points and rejects legacy truncated full point responses', async () => {
  expect(
    colmap4dRequestUrl(base, 'points', {
      stream: true,
      chunk: 20000,
      tracks_mode: 'sampled',
      max_tracks: 1000,
    }),
  ).toBe(
    '/proxy/node/_format/colmap4d/w/workflow/j/job/colmap4d/sparse/0?part=points&stream=true&chunk=20000&tracks_mode=sampled&max_tracks=1000',
  );
  expect(
    colmap4dRequestUrl(base, 'points', {
      stream: true,
      chunk: 100000,
      tracks_mode: 'all',
    }),
  ).toBe(
    '/proxy/node/_format/colmap4d/w/workflow/j/job/colmap4d/sparse/0?part=points&stream=true&chunk=100000&tracks_mode=all',
  );

  // Sampled track-first point stream passes through sampled_tracks metadata and query params
  const sampledLines = [
    JSON.stringify({
      format: 'colmap4d',
      part: 'points',
      chunk_index: 0,
      total: 474997,
      shown: 20000,
      chunk_shown: 20000,
      target_shown: 28893,
      tracks_mode: 'sampled',
      sampled_tracks: true,
      total_tracks: 16430,
      selected_tracks: 1000,
      done: false,
      files: [{name: 'points3D.bin', base64: btoa('p0')}],
    }),
    JSON.stringify({
      format: 'colmap4d',
      part: 'points',
      chunk_index: 1,
      total: 474997,
      shown: 28893,
      chunk_shown: 8893,
      target_shown: 28893,
      tracks_mode: 'sampled',
      sampled_tracks: true,
      total_tracks: 16430,
      selected_tracks: 1000,
      done: true,
      files: [{name: 'points3D.bin', base64: btoa('p1')}],
    }),
  ].join('\n') + '\n';
  const fetchSampledPts = vi.fn(async (url: string) => {
    expect(url).toBe(
      '/proxy/node/_format/colmap4d/w/workflow/j/job/colmap4d/sparse/0?part=points&stream=true&budget=200000&chunk=20000&tracks_mode=sampled&max_tracks=1000',
    );
    return new Response(sampledLines, {
      headers: {'content-type': 'application/x-ndjson'},
    });
  });
  vi.stubGlobal('fetch', fetchSampledPts);
  const sampledRes = await streamColmap4dPoints(base, {
    signal: new AbortController().signal,
    tracksMode: 'sampled',
    maxTracks: 1000,
    onChunk: () => {},
  });
  expect(sampledRes.shown).toBe(28893);
  expect(sampledRes.total).toBe(474997);
  expect(sampledRes.sampledTracks).toBe(true);
  expect(sampledRes.tracksMode).toBe('sampled');

  // Legacy backend ignoring tracks_mode=all and capping at 200,000/474,997 MUST reject!
  const legacyTruncated = JSON.stringify({
    format: 'colmap4d',
    part: 'points',
    chunk_index: 0,
    total: 474997,
    shown: 200000,
    chunk_shown: 200000,
    done: true,
    files: [{name: 'points3D.bin', base64: btoa('truncated')}],
  }) + '\n';
  const fetchAllLegacy = vi.fn(async (url: string) => {
    expect(url).toBe(
      '/proxy/node/_format/colmap4d/w/workflow/j/job/colmap4d/sparse/0?part=points&stream=true&budget=200000&chunk=100000&tracks_mode=all',
    );
    return new Response(legacyTruncated, {
      headers: {'content-type': 'application/x-ndjson'},
    });
  });
  vi.stubGlobal('fetch', fetchAllLegacy);
  await expect(
    streamColmap4dPoints(base, {
      signal: new AbortController().signal,
      tracksMode: 'all',
      chunk: 100000,
      onChunk: () => {},
    }),
  ).rejects.toThrow('全量点云');
});
