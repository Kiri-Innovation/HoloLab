import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import zlib from "node:zlib";

import {
  DEFAULT_GRAZING_ANGLE_DEG,
  DEFAULT_MAX_TRACKS,
  DEFAULT_TRACK_SAMPLE_SEED,
  DEFAULT_Z_JUMP_THRESHOLD,
  computeTrackEdgeJumpScores,
  computeTrackPointGrazingScores,
  grazingAngleDegToTan,
  resolveTrackScopeState,
  selectSampledTrackIndices,
  shouldBreakTrackEdge,
  shouldFilterTrackEdgeByGrazing,
} from "../hololab/types/pi4-output-beautified/track-filter.js";

function makeSingleTrackScene({ points, valid = null, centers = null, segments = null, timestamps = null }) {
  const frames = points.length;
  const tracks = new Float32Array(frames * 3);
  const validArr = new Uint8Array(frames);
  const centerArr = new Float32Array(frames * 3);
  for (let f = 0; f < frames; f++) {
    tracks[f * 3] = points[f][0];
    tracks[f * 3 + 1] = points[f][1];
    tracks[f * 3 + 2] = points[f][2];
    validArr[f] = valid ? valid[f] : 1;
    if (centers) {
      centerArr[f * 3] = centers[f][0];
      centerArr[f * 3 + 1] = centers[f][1];
      centerArr[f * 3 + 2] = centers[f][2];
    }
  }
  return {
    frames,
    queries: 1,
    tracks,
    valid: validArr,
    centers: centerArr,
    segments: segments ? Uint32Array.from(segments) : new Uint32Array(frames),
    timestamps: timestamps ? Float64Array.from(timestamps) : null,
  };
}

test("camera-motion invariance: moving camera + static or smooth world point produces zero jump score", () => {
  const points = [
    [0, 0, 5.0],
    [0.02, 0, 5.0],
    [0.04, 0, 5.0],
    [0.06, 0, 5.0],
    [0.08, 0, 5.0],
  ];
  const centers = [
    [0, 0, 0.0],
    [0, 0, 1.5],
    [0, 0, 2.8],
    [0, 0, 3.6],
    [0, 0, 4.1],
  ];
  const scores = computeTrackEdgeJumpScores(makeSingleTrackScene({ points, centers }));
  for (let f = 0; f < scores.length; f++) {
    assert.equal(shouldBreakTrackEdge(scores, f, true, DEFAULT_Z_JUMP_THRESHOLD), false);
  }
});

test("scale and rotation invariance: uniform scaling and 90-degree rotation yield identical scores", () => {
  const basePts = [
    [0, 0, 1.25],
    [0, 0, 1.25],
    [0, 0, 0.62],
    [0, 0, 0.62],
    [0, 0, 1.25],
  ];
  const sBase = computeTrackEdgeJumpScores(makeSingleTrackScene({ points: basePts }));
  const scaledPts = basePts.map(([x, y, z]) => [x * 17.5, y * 17.5, z * 17.5]);
  const sScaled = computeTrackEdgeJumpScores(makeSingleTrackScene({ points: scaledPts }));
  const rotPts = basePts.map(([x, y, z]) => [z, y, -x]);
  const sRot = computeTrackEdgeJumpScores(makeSingleTrackScene({ points: rotPts }));

  for (let i = 0; i < sBase.length; i++) {
    assert.ok(Math.abs(sBase[i] - sScaled[i]) < 1e-5, `scale mismatch at ${i}: ${sBase[i]} vs ${sScaled[i]}`);
    assert.ok(Math.abs(sBase[i] - sRot[i]) < 1e-5, `rotation mismatch at ${i}: ${sBase[i]} vs ${sRot[i]}`);
  }
  assert.deepEqual(
    [0, 1, 2, 3].map((f) => shouldBreakTrackEdge(sRot, f, true, DEFAULT_Z_JUMP_THRESHOLD)),
    [false, true, false, true],
  );
});

test("preserves extreme smooth constant-velocity radial motion (3 m/s), variable-FPS dropped frames, and hand-touching-face", () => {
  // 3.0 m/s smooth constant-velocity straight along ray (z: 1.0 -> 0.4 over 5 steps):
  // Physical dr = -0.12 every frame -> jumpScore_phys must be ~0!
  const fastRadial = [1.0, 0.88, 0.76, 0.64, 0.52, 0.40].map((z) => [0, 0, z]);
  const sFast = computeTrackEdgeJumpScores(makeSingleTrackScene({ points: fastRadial }));
  for (let f = 0; f < sFast.length; f++) {
    assert.equal(
      shouldBreakTrackEdge(sFast, f, true, DEFAULT_Z_JUMP_THRESHOLD),
      false,
      `constant-velocity radial edge ${f} should NOT be cut (score=${sFast[f]})`,
    );
  }

  // Variable-FPS / dropped frame: constant velocity 2 m/s, frame 2->3 has 3x dt!
  const vfrTimes = [0.0, 0.04, 0.08, 0.20, 0.24, 0.28];
  const vfrPts = vfrTimes.map((t) => [0, 0, 1.2 - 2.0 * t]);
  const sVfr = computeTrackEdgeJumpScores(makeSingleTrackScene({ points: vfrPts, timestamps: vfrTimes }));
  for (let f = 0; f < sVfr.length; f++) {
    assert.equal(
      shouldBreakTrackEdge(sVfr, f, true, DEFAULT_Z_JUMP_THRESHOLD),
      false,
      `VFR constant-velocity edge ${f} should NOT be cut (score=${sVfr[f]})`,
    );
  }

  // Hand smoothly approaching & touching face at similar depth (0.70 -> 0.74)
  const touchFace = [0, 1, 2, 3, 4, 5].map((i) => [0.004 * i, 0, 0.70 + 0.008 * i]);
  const sTouch = computeTrackEdgeJumpScores(makeSingleTrackScene({ points: touchFace }));
  for (let f = 0; f < sTouch.length; f++) {
    assert.equal(shouldBreakTrackEdge(sTouch, f, true, DEFAULT_Z_JUMP_THRESHOLD), false);
  }
});

test("lateral anisotropy protects fast lateral+depth motion while catching pure-depth sub-12% jumps", () => {
  // Fast lateral+depth step (lat_rel = 0.02, rho = 0.10, theta ~ 11.3 deg):
  // required = 0.05 + 5 * 0.02 = 0.15 > 0.10 -> preserved!
  const lateralFast = makeSingleTrackScene({
    points: [
      [0.0, 0, 1.0],
      [0.0, 0, 1.0],
      [0.02, 0, 1.10],
      [0.02, 0, 1.10],
    ],
  });
  const sLat = computeTrackEdgeJumpScores(lateralFast);
  assert.equal(shouldBreakTrackEdge(sLat, 1, true, DEFAULT_Z_JUMP_THRESHOLD), false);

  // Pure-depth 8% jump with near-zero lateral motion (theta ~ 0.2 deg): caught at default 5%!
  const pureDepth = makeSingleTrackScene({
    points: [
      [0.0, 0, 1.0],
      [0.0, 0, 1.0],
      [0.0002, 0, 1.08],
      [0.0002, 0, 1.08],
    ],
  });
  const sPure = computeTrackEdgeJumpScores(pureDepth);
  assert.equal(shouldBreakTrackEdge(sPure, 1, true, DEFAULT_Z_JUMP_THRESHOLD), true);
});

test("frame-coherent trend prevents false cuts on global per-frame depth drift while still catching coherent local patch jumps", () => {
  // 40 queries: ALL 40 shift coherently by +9% on frame 1->2 (global per-frame scale drift)
  const frames = 5;
  const queries = 40;
  const tracks = new Float32Array(frames * queries * 3);
  const valid = new Uint8Array(frames * queries).fill(1);
  const centers = new Float32Array(frames * 3);
  const zs = [1.0, 1.0, 1.09, 1.09, 1.09];
  for (let f = 0; f < frames; f++) {
    for (let q = 0; q < queries; q++) {
      tracks[(f * queries + q) * 3] = (q - 20) * 0.005;
      tracks[(f * queries + q) * 3 + 2] = zs[f];
    }
  }
  const sGlobal = computeTrackEdgeJumpScores({ frames, queries, tracks, valid, centers });
  for (let q = 0; q < queries; q++) {
    assert.equal(shouldBreakTrackEdge(sGlobal, 1 * queries + q, true, DEFAULT_Z_JUMP_THRESHOLD), false);
  }

  // Now make ONLY a 10-query patch jump by +15% on frame 1->2 while 30 surrounding queries stay at 1.0:
  for (let f = 2; f < frames; f++) {
    for (let q = 0; q < queries; q++) {
      tracks[(f * queries + q) * 3 + 2] = q < 10 ? 1.15 : 1.0;
    }
  }
  const sPatch = computeTrackEdgeJumpScores({ frames, queries, tracks, valid, centers });
  for (let q = 0; q < 10; q++) {
    assert.equal(shouldBreakTrackEdge(sPatch, 1 * queries + q, true, DEFAULT_Z_JUMP_THRESHOLD), true, `patch query ${q} must be caught`);
  }
  for (let q = 10; q < queries; q++) {
    assert.equal(shouldBreakTrackEdge(sPatch, 1 * queries + q, true, DEFAULT_Z_JUMP_THRESHOLD), false);
  }
});

test("catches dynamic-dynamic occlusion step, 2-frame occlusion ramp, and 1-frame spike without mutating valid", () => {
  const dynOcc = makeSingleTrackScene({
    points: [
      [0, 0, 0.75],
      [0, 0, 0.75],
      [0, 0, 0.58],
      [0, 0, 0.58],
      [0, 0, 0.75],
      [0, 0, 0.75],
    ],
  });
  const validBefore = Array.from(dynOcc.valid);
  const sDyn = computeTrackEdgeJumpScores(dynOcc);
  assert.deepEqual(Array.from(dynOcc.valid), validBefore, "valid array must never be mutated");
  assert.deepEqual(
    [0, 1, 2, 3, 4].map((f) => shouldBreakTrackEdge(sDyn, f, true, DEFAULT_Z_JUMP_THRESHOLD)),
    [false, true, false, true, false],
  );

  const ramp = makeSingleTrackScene({
    points: [
      [0, 0, 1.25],
      [0, 0, 1.25],
      [0, 0, 0.90],
      [0, 0, 0.62],
      [0, 0, 0.62],
      [0, 0, 0.62],
    ],
  });
  const sRamp = computeTrackEdgeJumpScores(ramp);
  assert.deepEqual(
    [0, 1, 2, 3, 4].map((f) => shouldBreakTrackEdge(sRamp, f, true, DEFAULT_Z_JUMP_THRESHOLD)),
    [false, true, true, false, false],
  );
});

test("respects segment boundaries, toggle OFF, and edge cases (0 queries / 1 frame)", () => {
  const empty = computeTrackEdgeJumpScores({ frames: 1, queries: 10, tracks: new Float32Array(30), valid: new Uint8Array(10), centers: new Float32Array(3) });
  assert.equal(empty.length, 0);

  const scene = makeSingleTrackScene({
    points: [
      [0, 0, 1.0],
      [0, 0, 0.5],
      [0, 0, 1.0],
      [0, 0, 1.0],
    ],
    segments: [0, 0, 1, 1],
  });
  const scores = computeTrackEdgeJumpScores(scene);
  assert.equal(shouldBreakTrackEdge(scores, 0, true, DEFAULT_Z_JUMP_THRESHOLD), true);
  assert.equal(shouldBreakTrackEdge(scores, 0, false, DEFAULT_Z_JUMP_THRESHOLD), false);
  assert.equal(scores[1], 0);
});

test("real cam9 beautified scene (5dce68c6): eliminates major + residual pure-depth jumps while preserving fast hand & pre/post occlusion", (t) => {
  const dir = "/cloud/cloud-ssd2/hololab/w/f81c2aa5-fccd-4082-80e4-372c7042f754/j/5dce68c6-dfa4-49f5-a5d0-af4578998919/beautified";
  if (!fs.existsSync(`${dir}/scene.json`) || !fs.existsSync(`${dir}/data.bin.gz`)) {
    t.skip("real cam9 beautified artifact not present on disk");
    return;
  }
  const manifest = JSON.parse(fs.readFileSync(`${dir}/scene.json`, "utf8"));
  const raw = zlib.gunzipSync(fs.readFileSync(`${dir}/data.bin.gz`));
  const arr = (name, Type) => {
    const spec = manifest.data.arrays[name];
    return new Type(raw.buffer, raw.byteOffset + spec.offset, spec.bytes / Type.BYTES_PER_ELEMENT);
  };
  const frames = manifest.frames;
  const queries = manifest.queries;
  const tracks = arr("track_xyz", Float32Array);
  const valid = arr("track_valid", Uint8Array);
  const centers = arr("camera_centers", Float32Array);
  const segments = arr("segments", Uint32Array);
  const timestamps = arr("timestamps", Float64Array);

  const t0 = performance.now();
  const scores = computeTrackEdgeJumpScores({ frames, queries, tracks, valid, centers, segments, timestamps });
  const elapsedMs = performance.now() - t0;

  assert.ok(elapsedMs < 2000, `precompute took too long: ${elapsedMs.toFixed(1)} ms`);

  // Major + previously missed residual artifacts MUST be broken at default 5%:
  const brokenCases = [
    ["A1 BG->FG mug q=4631 f24->25", 24, 4631],
    ["A1 FG->BG mug q=6561 f27->28", 27, 6561],
    ["A2 FG hand-slip out q=4630 f27->28", 27, 4630],
    ["C Dyn<->Dyn hand<->collar q=7691 f16->17", 16, 7691],
    ["C Dyn<->Dyn hand<->shoulder q=8507 f23->24", 23, 8507],
    ["R1 Head-top oscillation q=0 f21->22", 21, 0],
    ["R1 Head-top oscillation q=1 f22->23", 22, 1],
    ["R2 Mug whisker q=5534 f30->31", 30, 5534],
    ["R2 Mug whisker q=5850 f28->29", 28, 5850],
    ["R5a Armpit/collar ramp q=12200 f21->22", 21, 12200],
    ["R5a Collar sub-12% q=7910 f20->21", 20, 7910],
    ["R3 Torso/hem spike q=36514 f21->22", 21, 36514],
    ["R3 Elbow spike q=25105 f25->26", 25, 25105],
    ["R4 Box spike q=38317 f27->28", 27, 38317],
    ["R5b Finger-gap spike q=3962 f27->28 (19% rho)", 27, 3962],
    ["R5b Finger-gap spike q=3663 f49->50 (18.5% rho)", 49, 3663],
    ["R5b Finger-gap spike q=4026 f49->50 (17.1% rho)", 49, 4026],
    ["R5b Finger-gap spike q=3963 f31->32 (16.5% rho)", 31, 3963],
    ["R5b Finger-gap spike q=3724 f27->28 (16.5% rho)", 27, 3724],
  ];
  for (const [label, f, q] of brokenCases) {
    const idx = f * queries + q;
    assert.equal(
      shouldBreakTrackEdge(scores, idx, true, DEFAULT_Z_JUMP_THRESHOLD),
      true,
      `Expected broken edge for ${label} (score=${scores[idx].toFixed(4)})`,
    );
  }

  // Genuine fast waving hand (q=4795, max d2D=8.5 px/frame) MUST have 0 broken edges across all 60 frames!
  let handBroken = 0;
  for (let f = 0; f < frames - 1; f++) {
    if (shouldBreakTrackEdge(scores, f * queries + 4795, true, DEFAULT_Z_JUMP_THRESHOLD)) handBroken++;
  }
  assert.equal(handBroken, 0, `fast waving hand q=4795 had ${handBroken} false cuts`);

  // Pre-occlusion & post-occlusion edges of occluded queries MUST remain intact:
  const preservedCases = [
    ["pre-occ q=4631 f23->24", 23, 4631],
    ["post-occ q=6561 f28->29", 28, 6561],
    ["pre-slip q=4630 f26->27", 26, 4630],
    ["post-slip q=4630 f29->30", 29, 4630],
    ["pre-occ collar q=7691 f15->16", 15, 7691],
    ["post-occ shoulder q=8507 f24->25", 24, 8507],
  ];
  for (const [label, f, q] of preservedCases) {
    const idx = f * queries + q;
    assert.equal(
      shouldBreakTrackEdge(scores, idx, true, DEFAULT_Z_JUMP_THRESHOLD),
      false,
      `Expected preserved edge for ${label} (score=${scores[idx].toFixed(4)})`,
    );
  }

  let totalBroken = 0;
  for (let i = 0; i < scores.length; i++) {
    if (scores[i] >= DEFAULT_Z_JUMP_THRESHOLD) totalBroken++;
  }
  assert.ok(totalBroken > 4000 && totalBroken < 5500, `Unexpected cam9 totalBroken=${totalBroken}`);
  console.log(`[bench] cam9 5dce68c6 (60x53720): precompute=${elapsedMs.toFixed(1)}ms, totalBroken@5%=${totalBroken}`);
});

test("spatial grazing filter: scale/rotation/camera-motion invariance, sharp thin-finger preservation, and flying-pixel curtain rejection", () => {
  // 1D row of 10 pixels at focal = 400 px (lateral step ~ z / 400):
  //   u=0,1,2: real thin finger (z=0.660, 0.661, 0.662) -> sharp step right at u=2->3
  //   u=3,4,5: flying-pixel curtain ramp (z=0.74, 0.84, 0.92) -> steep on BOTH sides!
  //   u=6,7,8: real torso behind (z=0.980, 0.982, 0.983)
  //   u=9: isolated mask-rim background leak (z=1.500, no u=10 neighbor)
  const zs = [0.660, 0.661, 0.662, 0.740, 0.840, 0.920, 0.980, 0.982, 0.983, 1.500];
  const queries = zs.length;
  const frames = 2;
  const focal = 400;
  const queryUv = new Float32Array(queries * 2);
  const tracks = new Float32Array(frames * queries * 3);
  const valid = new Uint8Array(frames * queries).fill(1);
  const centers = new Float32Array([0, 0, 0, 0.3, -0.2, 0.5]); // moving camera between f=0 and f=1

  for (let f = 0; f < frames; f++) {
    const cx = centers[f * 3];
    const cy = centers[f * 3 + 1];
    const cz = centers[f * 3 + 2];
    for (let q = 0; q < queries; q++) {
      queryUv[q * 2] = q;
      queryUv[q * 2 + 1] = 10;
      const z = zs[q];
      const x = ((q - 5) / focal) * z;
      tracks[(f * queries + q) * 3] = cx + x;
      tracks[(f * queries + q) * 3 + 1] = cy;
      tracks[(f * queries + q) * 3 + 2] = cz + z;
    }
  }

  const validBefore = Array.from(valid);
  const scores = computeTrackPointGrazingScores({ frames, queries, tracks, valid, centers, queryUv });
  assert.deepEqual(Array.from(valid), validBefore, "valid array must never be mutated");

  const tanCut = grazingAngleDegToTan(DEFAULT_GRAZING_ANGLE_DEG);
  // Real finger (0,1,2) & real torso (6,7,8) MUST stay below cutoff (including sharp boundary pixels u=2 and u=6!):
  for (const q of [0, 1, 2, 6, 7, 8]) {
    assert.ok(scores[q] < tanCut, `real surface pixel u=${q} falsely flagged: tan=${scores[q].toFixed(2)}`);
  }
  // Flying-pixel curtain (3,4,5) & mask-rim background leak (9) MUST be flagged:
  for (const q of [3, 4, 5, 9]) {
    assert.ok(scores[q] >= tanCut, `flying/leak pixel u=${q} missed: tan=${scores[q].toFixed(2)}`);
  }
  // Camera translation between f=0 and f=1 must yield identical scores (within Float32 precision):
  for (let q = 0; q < queries; q++) {
    const tol = 1e-3 * Math.max(1, Math.abs(scores[q]));
    assert.ok(Math.abs(scores[q] - scores[queries + q]) <= tol, `camera motion changed grazing at q=${q}: ${scores[q]} vs ${scores[queries + q]}`);
  }
  // Uniform scale (13.7x) and 90-degree rotation invariance:
  const scaledTracks = Float32Array.from(tracks, (v) => v * 13.7);
  const scaledCenters = Float32Array.from(centers, (v) => v * 13.7);
  const sScaled = computeTrackPointGrazingScores({
    frames, queries, tracks: scaledTracks, valid, centers: scaledCenters, queryUv,
  });
  const rotTracks = new Float32Array(tracks.length);
  const rotCenters = new Float32Array(centers.length);
  for (let i = 0; i < tracks.length; i += 3) {
    rotTracks[i] = tracks[i + 2];
    rotTracks[i + 1] = tracks[i + 1];
    rotTracks[i + 2] = -tracks[i];
  }
  for (let i = 0; i < centers.length; i += 3) {
    rotCenters[i] = centers[i + 2];
    rotCenters[i + 1] = centers[i + 1];
    rotCenters[i + 2] = -centers[i];
  }
  const sRot = computeTrackPointGrazingScores({
    frames, queries, tracks: rotTracks, valid, centers: rotCenters, queryUv,
  });
  for (let i = 0; i < scores.length; i++) {
    const tol = 1e-3 * Math.max(1, Math.abs(scores[i]));
    assert.ok(Math.abs(scores[i] - sScaled[i]) <= tol, `scale mismatch at ${i}: ${scores[i]} vs ${sScaled[i]}`);
    assert.ok(Math.abs(scores[i] - sRot[i]) <= tol, `rot mismatch at ${i}: ${scores[i]} vs ${sRot[i]}`);
  }

  // Toggle OFF must disable filtering completely:
  assert.equal(shouldFilterTrackEdgeByGrazing(scores, 4, queries + 4, true, tanCut), true);
  assert.equal(shouldFilterTrackEdgeByGrazing(scores, 4, queries + 4, false, tanCut), false);
});

test("spatial grazing filter: sparse legacy query_uv (no 4-neighbors) and missing query_uv produce zero cuts", () => {
  const frames = 4;
  const queries = 8;
  const tracks = new Float32Array(frames * queries * 3);
  const valid = new Uint8Array(frames * queries).fill(1);
  const centers = new Float32Array(frames * 3);
  const sparseUv = new Float32Array([10, 10, 50, 20, 90, 30, 130, 40, 170, 50, 210, 60, 250, 70, 290, 80]);
  for (let f = 0; f < frames; f++) {
    for (let q = 0; q < queries; q++) {
      tracks[(f * queries + q) * 3 + 2] = 0.5 + q * 0.5;
    }
  }
  const sSparse = computeTrackPointGrazingScores({ frames, queries, tracks, valid, centers, queryUv: sparseUv });
  assert.ok(sSparse.every((v) => v === 0), "sparse tracks must yield zero grazing scores");

  const sMissing = computeTrackPointGrazingScores({ frames, queries, tracks, valid, centers, queryUv: null });
  assert.ok(sMissing.every((v) => v === 0), "missing query_uv must yield zero grazing scores");
});

test("real cam9 beautified scene (5dce68c6): spatial grazing filter removes red-circle & head-top flying curtains while preserving real surfaces & fast hand", (t) => {
  const dir = "/cloud/cloud-ssd2/hololab/w/f81c2aa5-fccd-4082-80e4-372c7042f754/j/5dce68c6-dfa4-49f5-a5d0-af4578998919/beautified";
  if (!fs.existsSync(`${dir}/scene.json`) || !fs.existsSync(`${dir}/data.bin.gz`)) {
    t.skip("real cam9 beautified artifact not present on disk");
    return;
  }
  const manifest = JSON.parse(fs.readFileSync(`${dir}/scene.json`, "utf8"));
  const raw = zlib.gunzipSync(fs.readFileSync(`${dir}/data.bin.gz`));
  const arr = (name, Type) => {
    const spec = manifest.data.arrays[name];
    return new Type(raw.buffer, raw.byteOffset + spec.offset, spec.bytes / Type.BYTES_PER_ELEMENT);
  };
  const frames = manifest.frames;
  const queries = manifest.queries;
  const tracks = arr("track_xyz", Float32Array);
  const valid = arr("track_valid", Uint8Array);
  const centers = arr("camera_centers", Float32Array);
  const queryUv = arr("query_uv", Float32Array);

  const t0 = performance.now();
  const grazing = computeTrackPointGrazingScores({ frames, queries, tracks, valid, centers, queryUv });
  const elapsedMs = performance.now() - t0;
  assert.ok(elapsedMs < 1500, `grazing precompute took too long: ${elapsedMs.toFixed(1)} ms`);

  const tanCut = grazingAngleDegToTan(DEFAULT_GRAZING_ANGLE_DEG);
  const f48 = 48;

  // Red-circle arm/plush <-> torso flying curtain pixels at f=48 (v0=265, u0=276..282) MUST be flagged:
  for (const q of [25871, 25872, 25873, 25874, 25875, 25876, 25877]) {
    assert.ok(
      grazing[f48 * queries + q] >= tanCut,
      `Expected red-circle flying pixel q=${q} at f=48 to be flagged (tan=${grazing[f48 * queries + q].toFixed(2)})`,
    );
  }
  // Head-top flying spikes at f=48 (u0=197, v0=59..62) MUST be flagged:
  for (const q of [9, 31, 58, 89]) {
    assert.ok(
      grazing[f48 * queries + q] >= tanCut,
      `Expected head-top flying pixel q=${q} at f=48 to be flagged (tan=${grazing[f48 * queries + q].toFixed(2)})`,
    );
  }
  // Real plush interior (q=25860..25866) & real torso (q=25880..25884) MUST be preserved:
  for (const q of [25860, 25863, 25866, 25880, 25882, 25884]) {
    assert.ok(
      grazing[f48 * queries + q] < tanCut,
      `Real surface pixel q=${q} at f=48 falsely flagged (tan=${grazing[f48 * queries + q].toFixed(2)})`,
    );
  }
  // Fast waving hand benchmark q=4795 MUST have 0 grazing cuts across all 60 frames:
  let handCuts = 0;
  for (let f = 0; f < frames - 1; f++) {
    if (shouldFilterTrackEdgeByGrazing(grazing, f * queries + 4795, (f + 1) * queries + 4795, true, tanCut)) {
      handCuts++;
    }
  }
  assert.equal(handCuts, 0, `fast waving hand q=4795 had ${handCuts} false grazing cuts`);

  // Overall retention across all 60 frames must remain > 96%:
  let validEdges = 0;
  let cutEdges = 0;
  for (let f = 0; f < frames - 1; f++) {
    const r0 = f * queries;
    const r1 = r0 + queries;
    for (let q = 0; q < queries; q++) {
      if (valid[r0 + q] && valid[r1 + q]) {
        validEdges++;
        if (shouldFilterTrackEdgeByGrazing(grazing, r0 + q, r1 + q, true, tanCut)) cutEdges++;
      }
    }
  }
  const cutPct = (100 * cutEdges) / validEdges;
  assert.ok(cutPct > 1.0 && cutPct < 4.0, `Unexpected grazing cut ratio: ${cutPct.toFixed(2)}%`);
  console.log(`[bench] cam9 5dce68c6 grazing: precompute=${elapsedMs.toFixed(1)}ms, cutEdges@76deg=${cutEdges}/${validEdges} (${cutPct.toFixed(2)}%)`);
});

test("track-ID sampling: shared default cap 4096, unbiased, deterministic, handles <cap and 0", () => {
  assert.equal(DEFAULT_MAX_TRACKS, 4096);
  assert.equal(DEFAULT_TRACK_SAMPLE_SEED, 0);

  // Zero tracks
  const zero = selectSampledTrackIndices(0);
  assert.equal(zero.length, 0);
  const zeroScope = resolveTrackScopeState({ totalTracks: 0, mode: "sampled", sampledIndices: zero });
  assert.deepEqual(
    { shown: zeroScope.shownTracks, total: zeroScope.totalTracks, isSampled: zeroScope.isSampled },
    { shown: 0, total: 0, isSampled: false },
  );

  // Legacy sparse & mid-size (< 4096, e.g., 64 and 2,366) retain every track without sampling
  for (const underCount of [64, 2366]) {
    const under = selectSampledTrackIndices(underCount);
    assert.equal(under.length, underCount);
    assert.equal(under[0], 0);
    assert.equal(under[underCount - 1], underCount - 1);
    const underScope = resolveTrackScopeState({ totalTracks: underCount, mode: "sampled", sampledIndices: under });
    assert.equal(underScope.shownTracks, underCount);
    assert.equal(underScope.totalTracks, underCount);
    assert.equal(underScope.isSampled, false);
    assert.equal(underScope.activeIndices, null);
  }

  // Dense scene (53,720 queries): exact 4096 distinct sorted track IDs, deterministic, unbiased across quartiles
  const dense1 = selectSampledTrackIndices(53720);
  const dense2 = selectSampledTrackIndices(53720);
  assert.equal(dense1.length, 4096);
  assert.deepEqual(Array.from(dense1), Array.from(dense2));
  const uniq = new Set(dense1);
  assert.equal(uniq.size, 4096);
  for (let i = 1; i < dense1.length; i++) {
    assert.ok(dense1[i] > dense1[i - 1], "selected track IDs must be strictly ascending");
  }
  // Check quartile balance (expected ~1024 each; unbiased random sample should sit well within [900, 1150])
  const quartiles = [0, 0, 0, 0];
  for (const id of dense1) {
    const q = Math.min(3, Math.floor((id * 4) / 53720));
    quartiles[q]++;
  }
  for (const count of quartiles) {
    assert.ok(count >= 900 && count <= 1150, `Unexpected quartile skew: ${quartiles.join(",")}`);
  }

  // Scope switching between sampled and all is reversible and lossless
  const sScope = resolveTrackScopeState({ totalTracks: 53720, mode: "sampled", sampledIndices: dense1 });
  assert.equal(sScope.shownTracks, 4096);
  assert.equal(sScope.totalTracks, 53720);
  assert.equal(sScope.isSampled, true);
  assert.equal(sScope.activeIndices, dense1);

  const aScope = resolveTrackScopeState({ totalTracks: 53720, mode: "all", sampledIndices: dense1 });
  assert.equal(aScope.shownTracks, 53720);
  assert.equal(aScope.totalTracks, 53720);
  assert.equal(aScope.isSampled, false);
  assert.equal(aScope.activeIndices, null);
});
