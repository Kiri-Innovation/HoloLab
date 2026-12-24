import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import zlib from "node:zlib";

import {
  DEFAULT_Z_JUMP_THRESHOLD,
  computeTrackEdgeJumpScores,
  shouldBreakTrackEdge,
} from "../hololab/types/pi4-output-beautified/track-filter.js";

function makeSingleTrackScene({ points, valid = null, centers = null, segments = null }) {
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
  // Camera aggressively dollies forward toward the point (+Z), changing raw camera depth by >50% per frame!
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

  // Scale by 17.5x (arbitrary non-metric unit)
  const scaledPts = basePts.map(([x, y, z]) => [x * 17.5, y * 17.5, z * 17.5]);
  const sScaled = computeTrackEdgeJumpScores(makeSingleTrackScene({ points: scaledPts }));

  // Rotate 90 deg so viewing ray is along +X (global World-Z is 0 everywhere!)
  const rotPts = basePts.map(([x, y, z]) => [z, y, -x]);
  const sRot = computeTrackEdgeJumpScores(makeSingleTrackScene({ points: rotPts }));

  for (let i = 0; i < sBase.length; i++) {
    assert.ok(Math.abs(sBase[i] - sScaled[i]) < 1e-5, `scale mismatch at ${i}: ${sBase[i]} vs ${sScaled[i]}`);
    assert.ok(Math.abs(sBase[i] - sRot[i]) < 1e-5, `rotation mismatch at ${i}: ${sBase[i]} vs ${sRot[i]}`);
  }
  // Exact BG->FG and FG->BG edges flagged; pre/post valid edges kept!
  assert.equal(shouldBreakTrackEdge(sRot, 0, true, DEFAULT_Z_JUMP_THRESHOLD), false);
  assert.equal(shouldBreakTrackEdge(sRot, 1, true, DEFAULT_Z_JUMP_THRESHOLD), true);
  assert.equal(shouldBreakTrackEdge(sRot, 2, true, DEFAULT_Z_JUMP_THRESHOLD), false);
  assert.equal(shouldBreakTrackEdge(sRot, 3, true, DEFAULT_Z_JUMP_THRESHOLD), true);
});

test("preserves smooth fast radial motion and close-depth hand-approaching-face contact", () => {
  // Extreme 3.0 m/s smooth radial motion straight along ray (z: 1.0 -> 0.4 over 5 steps, rho ~ 0.13..0.23)
  const fastRadial = [1.0, 0.88, 0.76, 0.64, 0.52, 0.40].map((z) => [0, 0, z]);
  const sFast = computeTrackEdgeJumpScores(makeSingleTrackScene({ points: fastRadial }));
  for (let f = 0; f < sFast.length; f++) {
    assert.equal(
      shouldBreakTrackEdge(sFast, f, true, DEFAULT_Z_JUMP_THRESHOLD),
      false,
      `smooth fast radial edge ${f} should NOT be cut (score=${sFast[f]})`,
    );
  }

  // Hand smoothly approaching & touching face at similar depth (0.70 -> 0.74)
  const touchFace = [0, 1, 2, 3, 4, 5].map((i) => [0.004 * i, 0, 0.70 + 0.008 * i]);
  const sTouch = computeTrackEdgeJumpScores(makeSingleTrackScene({ points: touchFace }));
  for (let f = 0; f < sTouch.length; f++) {
    assert.equal(shouldBreakTrackEdge(sTouch, f, true, DEFAULT_Z_JUMP_THRESHOLD), false);
  }
});

test("catches dynamic-dynamic occlusion step, 2-frame occlusion ramp, and 1-frame spike without mutating valid", () => {
  // Dynamic hand occluding dynamic face/shoulder (z: 0.75 -> 0.58 -> 0.75)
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

  // 2-frame occlusion ramp (1.25 -> 0.90 -> 0.62) — BOTH ramp edges caught, steady segments preserved!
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

  // 1-frame depth spike (0.65 -> 1.20 -> 0.65): both edges broken, pre/post preserved
  const spike = makeSingleTrackScene({
    points: [
      [0, 0, 0.65],
      [0, 0, 0.65],
      [0, 0, 1.20],
      [0, 0, 0.65],
      [0, 0, 0.65],
    ],
  });
  const sSpike = computeTrackEdgeJumpScores(spike);
  assert.deepEqual(
    [0, 1, 2, 3].map((f) => shouldBreakTrackEdge(sSpike, f, true, DEFAULT_Z_JUMP_THRESHOLD)),
    [false, true, true, false],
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
  assert.equal(shouldBreakTrackEdge(scores, 0, false, DEFAULT_Z_JUMP_THRESHOLD), false, "disabled toggle must never break edges");
  assert.equal(scores[1], 0, "cross-segment edge gets score 0");
});

test("real cam9 beautified scene (5dce68c6): exact target jump removal and fast precompute", (t) => {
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

  const t0 = performance.now();
  const scores = computeTrackEdgeJumpScores({ frames, queries, tracks, valid, centers, segments });
  const elapsedMs = performance.now() - t0;

  assert.ok(elapsedMs < 2000, `precompute took too long: ${elapsedMs.toFixed(1)} ms`);

  // Representative known artifacts MUST be broken at default threshold (0.12):
  const brokenCases = [
    ["A1 BG->FG mug q=4631 f24->25", 24, 4631],
    ["A1 BG->FG mug q=5032 f23->24", 23, 5032],
    ["A1 FG->BG mug q=6561 f27->28", 27, 6561],
    ["A2 FG hand-slip out q=4630 f27->28", 27, 4630],
    ["A2 FG hand-slip back q=4630 f28->29", 28, 4630],
    ["C Dyn<->Dyn hand<->collar q=7691 f16->17", 16, 7691],
    ["C Dyn<->Dyn hand<->shoulder q=8507 f23->24", 23, 8507],
    ["C Dyn<->Dyn hand<->shoulder q=7902 f53->54", 53, 7902],
  ];
  for (const [label, f, q] of brokenCases) {
    const idx = f * queries + q;
    assert.equal(
      shouldBreakTrackEdge(scores, idx, true, DEFAULT_Z_JUMP_THRESHOLD),
      true,
      `Expected broken edge for ${label} (score=${scores[idx].toFixed(4)})`,
    );
  }

  // Pre-occlusion & post-occlusion edges of the SAME queries MUST remain intact:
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
  assert.ok(totalBroken > 2500 && totalBroken < 3500, `Unexpected cam9 totalBroken=${totalBroken}`);
  console.log(`[bench] cam9 5dce68c6 (60x53720): precompute=${elapsedMs.toFixed(1)}ms, totalBroken@12%=${totalBroken}`);
});
