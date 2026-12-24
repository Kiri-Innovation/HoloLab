/**
 * Pure camera-sightline depth-jump detector for `pi4-output-beautified` tracks.
 *
 * Semantics:
 * - Never mutates `track_xyz` or `track_valid` (all valid 3D points stay intact).
 * - Never bridges or interpolates across broken edges.
 * - Does not use `dynamic_mask` inside/outside heuristics (handles both BG<->FG
 *   and dynamic<->dynamic self-occlusion identically).
 * - Evaluates each consecutive valid edge `(f -> f + 1, q)` strictly in per-frame
 *   camera-sightline coordinates:
 *     1. Scale-invariant (`worldScale` / `metric_scale` cancels identically).
 *     2. World-axis-invariant (never uses global World-Z).
 *     3. Camera-motion-invariant (projects world displacement `dP` onto the midpoint
 *        camera-to-point viewing ray rather than subtracting raw depths across moving
 *        camera centers).
 *     4. Frame-time-aware (normalizes neighbor radial velocities by `dt` when
 *        non-uniform `timestamps` are present, so variable-FPS / dropped-frame
 *        steady motion is not falsely cut).
 *     5. Pure-depth anisotropy (`score = jumpScore_phys - alpha * lat_rel`,
 *        requiring `theta <= maxRayAngleDeg`): pure depth-axis jumps with near-zero
 *        lateral motion trigger at `threshold` (default `5%`), whereas fast lateral+depth
 *        motion (waving hands, spinning limbs) automatically requires a proportionally
 *        larger radial discontinuity (`threshold + 5 * lat_rel`).
 *     6. Surrounding-trend outlier check:
 *        - Temporal trend: physical radial velocity discontinuity
 *          `min(|dr_f|, median_{k in N_3(f)} |dr_f - dr_k * (dt_f / dt_k)|) / min(r_f, r_{f+1})`
 *          preserves constant-velocity radial motion at any speed (even 3+ m/s straight
 *          along the ray!) while catching 1-frame steps, 2-frame occlusion ramps,
 *          1-frame spikes, and coherent-patch occlusions.
 *        - Frame-coherent trend: for moderate jumps (`|rho| < 0.25`) on frames with
 *          `>= 32` active edges, caps the score by `|rho_signed - frame_median_rho| / 0.7`
 *          so whole-body coherent radial shifts or global per-frame depth scale drifts
 *          are not falsely fragmented.
 */

export const DEFAULT_Z_JUMP_THRESHOLD = 0.05;
export const DEFAULT_MAX_RAY_ANGLE_DEG = 12;
export const DEFAULT_LATERAL_PENALTY = 5.0;
export const DEFAULT_MAX_LATERAL_PENALTY = 0.09;
export const DEFAULT_TEMPORAL_HALF_WINDOW = 3;
export const DEFAULT_FRAME_TREND_MIN_EDGES = 32;
export const DEFAULT_FRAME_TREND_MAX_RHO = 0.25;
export const DEFAULT_FRAME_TREND_RATIO = 0.7;
export const DEFAULT_GRAZING_ANGLE_DEG = 76;
export const DEFAULT_MAX_TRACKS = 1000;
export const DEFAULT_TRACK_SAMPLE_SEED = 0;
const EPS = 1e-9;

function mulberry32(seed) {
  let state = (seed >>> 0);
  return function nextUint32() {
    state = (state + 0x6d2b79f5) >>> 0;
    let t = Math.imul(state ^ (state >>> 15), 1 | state);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0);
  };
}

function nextUniformInt(nextUint32, range) {
  // Rejection sampling eliminates modulo bias completely.
  const limit = Math.floor(0x100000000 / range) * range;
  let value = nextUint32();
  while (value >= limit) value = nextUint32();
  return value % range;
}

/**
 * Unbiased, deterministic random selection of track indices without replacement.
 *
 * Uses seeded Mulberry32 + rejection-sampled partial Fisher-Yates shuffle over
 * `[0, totalTracks)` and returns the selected track IDs sorted ascending for
 * cache-friendly rendering. Never mutates track data or scrambles track identity.
 *
 * @param {number} totalTracks
 * @param {number} [maxTracks=DEFAULT_MAX_TRACKS]
 * @param {number} [seed=DEFAULT_TRACK_SAMPLE_SEED]
 * @returns {Uint32Array}
 */
export function selectSampledTrackIndices(
  totalTracks,
  maxTracks = DEFAULT_MAX_TRACKS,
  seed = DEFAULT_TRACK_SAMPLE_SEED,
) {
  const n = Number.isSafeInteger(totalTracks) && totalTracks > 0 ? totalTracks : 0;
  const cap = Number.isSafeInteger(maxTracks) && maxTracks > 0 ? maxTracks : DEFAULT_MAX_TRACKS;
  if (n === 0) return new Uint32Array(0);
  if (n <= cap) {
    const all = new Uint32Array(n);
    for (let i = 0; i < n; i++) all[i] = i;
    return all;
  }
  const pool = new Uint32Array(n);
  for (let i = 0; i < n; i++) pool[i] = i;
  const nextUint32 = mulberry32(seed);
  for (let i = 0; i < cap; i++) {
    const j = i + nextUniformInt(nextUint32, n - i);
    const tmp = pool[i];
    pool[i] = pool[j];
    pool[j] = tmp;
  }
  const selected = pool.slice(0, cap);
  selected.sort();
  return selected;
}

/**
 * Resolve active track display state for Beautify Viewer without mutating scene arrays.
 */
export function resolveTrackScopeState({
  totalTracks,
  mode = "sampled",
  sampledIndices = null,
  maxTracks = DEFAULT_MAX_TRACKS,
}) {
  const total = Number.isSafeInteger(totalTracks) && totalTracks > 0 ? totalTracks : 0;
  const normalizedMode = mode === "all" ? "all" : "sampled";
  if (total === 0) {
    return {
      mode: normalizedMode,
      activeIndices: null,
      shownTracks: 0,
      totalTracks: 0,
      isSampled: false,
      exceedsCap: false,
    };
  }
  const exceedsCap = total > maxTracks;
  if (normalizedMode === "all" || !exceedsCap) {
    return {
      mode: normalizedMode,
      activeIndices: null,
      shownTracks: total,
      totalTracks: total,
      isSampled: false,
      exceedsCap,
    };
  }
  const indices = sampledIndices instanceof Uint32Array
    ? sampledIndices
    : selectSampledTrackIndices(total, maxTracks, DEFAULT_TRACK_SAMPLE_SEED);
  return {
    mode: "sampled",
    activeIndices: indices,
    shownTracks: indices.length,
    totalTracks: total,
    isSampled: indices.length < total,
    exceedsCap,
  };
}

function quickselectMedian(values, length) {
  if (length <= 0) return 0;
  let left = 0;
  let right = length - 1;
  const k = length >> 1;
  while (left < right) {
    const mid = (left + right) >> 1;
    const pivot = values[mid];
    values[mid] = values[right];
    values[right] = pivot;
    let store = left;
    for (let i = left; i < right; i++) {
      if (values[i] < pivot) {
        const tmp = values[store];
        values[store] = values[i];
        values[i] = tmp;
        store++;
      }
    }
    values[right] = values[store];
    values[store] = pivot;
    if (store === k) break;
    if (store < k) left = store + 1;
    else right = store - 1;
  }
  if (length & 1) return values[k];
  let maxLeft = -Infinity;
  for (let i = 0; i < k; i++) {
    if (values[i] > maxLeft) maxLeft = values[i];
  }
  return 0.5 * (maxLeft + values[k]);
}

/**
 * Compute per-edge pure-depth jump scores for all `(frames - 1) * queries` slots.
 *
 * Comparing `scores[edgeIdx] >= threshold` is algebraically equivalent to:
 *   `theta <= maxRayAngleDeg`
 *   AND `jumpScore_phys >= threshold + lateralPenalty * lat_rel`
 *   AND `(validCount < 32 || |rho| >= 0.25 || |rho_signed - frameMed| >= 0.7 * threshold)`.
 *
 * @param {object} params
 * @param {number} params.frames
 * @param {number} params.queries
 * @param {Float32Array | number[]} params.tracks - `[frames, queries, 3]`
 * @param {Uint8Array | number[]} params.valid - `[frames, queries]`
 * @param {Float32Array | number[]} params.centers - `[frames, 3]` camera centers
 * @param {Uint32Array | number[]} [params.segments] - `[frames]` segment IDs
 * @param {Float64Array | number[]} [params.timestamps] - `[frames]` seconds (optional)
 * @param {number} [params.maxRayAngleDeg]
 * @param {number} [params.lateralPenalty]
 * @param {number} [params.halfWindow]
 * @returns {Float32Array} Flat `(frames - 1) * queries` array of non-negative scores
 */
export function computeTrackEdgeJumpScores({
  frames,
  queries,
  tracks,
  valid,
  centers,
  segments = null,
  timestamps = null,
  maxRayAngleDeg = DEFAULT_MAX_RAY_ANGLE_DEG,
  lateralPenalty = DEFAULT_LATERAL_PENALTY,
  maxLateralPenalty = DEFAULT_MAX_LATERAL_PENALTY,
  halfWindow = DEFAULT_TEMPORAL_HALF_WINDOW,
}) {
  const edgeFrames = Math.max(0, (frames | 0) - 1);
  const qCount = Math.max(0, queries | 0);
  const totalEdges = edgeFrames * qCount;
  const scores = new Float32Array(totalEdges);
  if (totalEdges === 0 || !tracks || !valid || !centers) return scores;

  const minCosTheta = Math.cos((maxRayAngleDeg * Math.PI) / 180);
  const halfWin = Math.max(0, halfWindow | 0);
  const alpha = Math.max(0, lateralPenalty);
  const maxLatPen = Math.max(0, maxLateralPenalty);

  // Per-edge-frame dt (defaults to 1.0 when timestamps are omitted or non-positive).
  const dt = new Float64Array(edgeFrames);
  for (let f = 0; f < edgeFrames; f++) {
    const rawDt = timestamps ? timestamps[f + 1] - timestamps[f] : 1;
    dt[f] = Number.isFinite(rawDt) && rawDt > EPS ? rawDt : 1;
  }

  // Pass 1: compute signed world radial displacement `drSigned`, inverse `rMin`,
  // lateral relative step `latRel`, ray-alignment flag, and per-frame median `rhoSigned`.
  // NaN in `drSigned` marks invalid or cross-segment edges cleanly.
  const drSigned = new Float32Array(totalEdges);
  const rMinArr = new Float32Array(totalEdges);
  const latRelArr = new Float32Array(totalEdges);
  const rayAligned = new Uint8Array(totalEdges);
  const frameMedRho = new Float64Array(edgeFrames);
  const frameValidCount = new Int32Array(edgeFrames);
  const scratchRho = new Float32Array(qCount);

  for (let f = 0; f < edgeFrames; f++) {
    const segBreak = segments ? segments[f] !== segments[f + 1] : false;
    const edgeRow = f * qCount;
    if (segBreak) {
      drSigned.fill(NaN, edgeRow, edgeRow + qCount);
      continue;
    }
    const c0Idx = f * 3;
    const c1Idx = c0Idx + 3;
    const c0x = centers[c0Idx];
    const c0y = centers[c0Idx + 1];
    const c0z = centers[c0Idx + 2];
    const c1x = centers[c1Idx];
    const c1y = centers[c1Idx + 1];
    const c1z = centers[c1Idx + 2];

    const vRow0 = edgeRow;
    const vRow1 = edgeRow + qCount;
    let vCount = 0;

    for (let q = 0; q < qCount; q++) {
      const eIdx = edgeRow + q;
      if (!valid[vRow0 + q] || !valid[vRow1 + q]) {
        drSigned[eIdx] = NaN;
        continue;
      }
      const p0Idx = (vRow0 + q) * 3;
      const p1Idx = (vRow1 + q) * 3;
      const p0x = tracks[p0Idx];
      const p0y = tracks[p0Idx + 1];
      const p0z = tracks[p0Idx + 2];
      const p1x = tracks[p1Idx];
      const p1y = tracks[p1Idx + 1];
      const p1z = tracks[p1Idx + 2];

      const v0x = p0x - c0x;
      const v0y = p0y - c0y;
      const v0z = p0z - c0z;
      const v1x = p1x - c1x;
      const v1y = p1y - c1y;
      const v1z = p1z - c1z;

      const r0 = Math.sqrt(v0x * v0x + v0y * v0y + v0z * v0z);
      const r1 = Math.sqrt(v1x * v1x + v1y * v1y + v1z * v1z);
      const rMin = r0 < r1 ? r0 : r1;
      if (!(rMin > 1e-6)) {
        drSigned[eIdx] = NaN;
        continue;
      }

      const invR0 = 1 / r0;
      const invR1 = 1 / r1;
      const umx = v0x * invR0 + v1x * invR1;
      const umy = v0y * invR0 + v1y * invR1;
      const umz = v0z * invR0 + v1z * invR1;
      const umLen = Math.sqrt(umx * umx + umy * umy + umz * umz);
      if (!(umLen > EPS)) {
        drSigned[eIdx] = NaN;
        continue;
      }
      const invUm = 1 / umLen;
      const ux = umx * invUm;
      const uy = umy * invUm;
      const uz = umz * invUm;

      const dpx = p1x - p0x;
      const dpy = p1y - p0y;
      const dpz = p1z - p0z;
      const stepSq = dpx * dpx + dpy * dpy + dpz * dpz;
      const step3d = Math.sqrt(stepSq);
      const dr = dpx * ux + dpy * uy + dpz * uz;
      const drAbs = Math.abs(dr);

      drSigned[eIdx] = dr;
      rMinArr[eIdx] = rMin;
      scratchRho[vCount++] = dr / rMin;

      if (step3d > EPS && drAbs >= minCosTheta * step3d) {
        const latSq = stepSq - dr * dr;
        latRelArr[eIdx] = latSq > 0 ? Math.sqrt(latSq) / rMin : 0;
        rayAligned[eIdx] = 1;
      }
    }

    frameValidCount[f] = vCount;
    if (vCount >= DEFAULT_FRAME_TREND_MIN_EDGES) {
      frameMedRho[f] = quickselectMedian(scratchRho, vCount);
    }
  }

  // Pass 2: physical temporal velocity discontinuity minus lateral anisotropy penalty,
  // capped by frame-coherent trend deviation for moderate jumps.
  const maxNeighbors = halfWin * 2;
  const diffs = new Float64Array(Math.max(1, maxNeighbors));
  const invFrameRatio = 1 / DEFAULT_FRAME_TREND_RATIO;

  for (let f = 0; f < edgeFrames; f++) {
    const edgeRow = f * qCount;
    const fSeg = segments ? segments[f] : 0;
    const fDt = dt[f];
    const useFrameTrend = frameValidCount[f] >= DEFAULT_FRAME_TREND_MIN_EDGES;
    const fMed = frameMedRho[f];
    const lo = Math.max(0, f - halfWin);
    const hi = Math.min(edgeFrames - 1, f + halfWin);

    for (let q = 0; q < qCount; q++) {
      const eIdx = edgeRow + q;
      if (!rayAligned[eIdx]) continue;
      const curDr = drSigned[eIdx];
      const curDrAbs = Math.abs(curDr);
      if (!(curDrAbs > 0)) continue;
      const rMin = rMinArr[eIdx];

      let count = 0;
      for (let k = lo; k <= hi; k++) {
        if (k === f) continue;
        if (segments && (segments[k] !== fSeg || segments[k + 1] !== fSeg)) continue;
        const nrDr = drSigned[k * qCount + q];
        if (!Number.isFinite(nrDr)) continue;
        // Scale neighbor displacement by `fDt / dt[k]` to compare physical radial velocities.
        const expectedDr = nrDr * (fDt / dt[k]);
        const d = Math.abs(curDr - expectedDr);
        let pos = count++;
        while (pos > 0 && diffs[pos - 1] > d) {
          diffs[pos] = diffs[pos - 1];
          pos--;
        }
        diffs[pos] = d;
      }

      let discDr = curDrAbs;
      if (count > 0) {
        const mid = count >> 1;
        const med = (count & 1) ? diffs[mid] : 0.5 * (diffs[mid - 1] + diffs[mid]);
        if (med < discDr) discDr = med;
      }

      const rawLatPen = alpha * latRelArr[eIdx];
      const latPen = rawLatPen < maxLatPen ? rawLatPen : maxLatPen;
      let score = discDr / rMin - latPen;
      if (!(score > 0)) continue;

      if (useFrameTrend) {
        const rho = curDr / rMin;
        if (Math.abs(rho) < DEFAULT_FRAME_TREND_MAX_RHO) {
          const frameCap = Math.abs(rho - fMed) * invFrameRatio;
          if (frameCap < score) score = frameCap;
        }
      }

      if (score > 0) scores[eIdx] = score;
    }
  }

  return scores;
}

/**
 * Helper predicate for rendering or inspecting whether edge `(edgeFrame -> edgeFrame + 1, query)`
 * should be broken under the current depth-jump filter toggle and threshold.
 */
export function shouldBreakTrackEdge(jumpScores, edgeIdx, enabled, threshold) {
  if (!enabled || !jumpScores || !(threshold > 0)) return false;
  return jumpScores[edgeIdx] >= threshold;
}

/**
 * Convert a grazing-angle cutoff in degrees (e.g. `76` deg) to `tan(theta)`.
 */
export function grazingAngleDegToTan(angleDeg) {
  if (!Number.isFinite(angleDeg) || angleDeg <= 0 || angleDeg >= 90) return Infinity;
  return Math.tan((angleDeg * Math.PI) / 180);
}

/**
 * Compute per-`(frame, query)` single-frame spatial grazing-angle tangents `tan(theta_grazing)`
 * from 4-connected pixel-grid neighbors in `query_uv` (`[queries, 2]`).
 *
 * Semantics:
 * - Never mutates `track_xyz` or `track_valid`.
 * - Strictly scale-, rotation-, translation-, and camera-motion-invariant (evaluated
 *   at each single frame `f` against `centers[f]`).
 * - Uses two-sided opposing-neighbor `min(|tan_neg|, |tan_pos|)` per image axis with
 *   inward-neighbor fallback at mask rims (`valid === 0` outside `dynamic_mask`):
 *     - Real sharp boundaries (thin fingers, face, plush edges) keep a small grazing
 *       score because their interior neighbor lies at nearly the same depth.
 *     - Monocular depth-bleeding / flying-pixel curtains spanning foreground-to-background
 *       gaps have steep grazing slopes on BOTH sides along the cross-edge axis, yielding
 *       large `tan(theta_grazing)` (`>= 4..30+`, i.e. `76°–88°`).
 *     - Mask-rim background leaks (e.g. head-top hair rim leaking onto back wall) have
 *       only an inward foreground neighbor at very different depth, also yielding huge
 *       `tan(theta_grazing)`.
 * - Legacy sparse track exports (e.g. `Q = 64` random queries with no 4-connected
 *   `query_uv` neighbors) return all zeros in `< 1 ms` with zero false cuts.
 *
 * @param {object} params
 * @param {number} params.frames
 * @param {number} params.queries
 * @param {Float32Array | number[]} params.tracks - `[frames, queries, 3]`
 * @param {Uint8Array | number[]} params.valid - `[frames, queries]`
 * @param {Float32Array | number[]} params.centers - `[frames, 3]`
 * @param {Float32Array | number[] | null} params.queryUv - `[queries, 2]` pixel `(u, v)`
 * @returns {Float32Array} Flat `frames * queries` array of non-negative `tan(theta_grazing)`
 */
export function computeTrackPointGrazingScores({
  frames,
  queries,
  tracks,
  valid,
  centers,
  queryUv,
}) {
  const fCount = Math.max(0, frames | 0);
  const qCount = Math.max(0, queries | 0);
  const totalPoints = fCount * qCount;
  const scores = new Float32Array(totalPoints);
  if (totalPoints === 0 || !tracks || !valid || !centers || !queryUv || queryUv.length < qCount * 2) {
    return scores;
  }

  // Build 4-connected integer grid topology strictly from `query_uv`.
  const us = new Int32Array(qCount);
  const vs = new Int32Array(qCount);
  let minU = Infinity;
  let maxU = -Infinity;
  let minV = Infinity;
  let maxV = -Infinity;
  let finiteCount = 0;

  for (let q = 0; q < qCount; q++) {
    const rawU = queryUv[q * 2];
    const rawV = queryUv[q * 2 + 1];
    if (!Number.isFinite(rawU) || !Number.isFinite(rawV)) {
      us[q] = -2147483648;
      vs[q] = -2147483648;
      continue;
    }
    const u = Math.round(rawU);
    const v = Math.round(rawV);
    us[q] = u;
    vs[q] = v;
    if (u < minU) minU = u;
    if (u > maxU) maxU = u;
    if (v < minV) minV = v;
    if (v > maxV) maxV = v;
    finiteCount++;
  }
  if (finiteCount < 2) return scores;

  const qR = new Int32Array(qCount).fill(-1);
  const qD = new Int32Array(qCount).fill(-1);
  const gridW = maxU - minU + 1;
  const gridH = maxV - minV + 1;
  let neighborPairs = 0;

  if (gridW > 0 && gridH > 0 && gridW * gridH <= 16_777_216) {
    const grid = new Int32Array(gridW * gridH).fill(-1);
    for (let q = 0; q < qCount; q++) {
      const u = us[q];
      if (u === -2147483648) continue;
      grid[(vs[q] - minV) * gridW + (u - minU)] = q;
    }
    for (let q = 0; q < qCount; q++) {
      const u = us[q];
      if (u === -2147483648) continue;
      const gx = u - minU;
      const gy = vs[q] - minV;
      const idx = gy * gridW + gx;
      if (gx + 1 < gridW) {
        const nr = grid[idx + 1];
        if (nr >= 0) {
          qR[q] = nr;
          neighborPairs++;
        }
      }
      if (gy + 1 < gridH) {
        const nd = grid[idx + gridW];
        if (nd >= 0) {
          qD[q] = nd;
          neighborPairs++;
        }
      }
    }
  } else {
    const map = new Map();
    for (let q = 0; q < qCount; q++) {
      if (us[q] === -2147483648) continue;
      map.set(`${us[q]},${vs[q]}`, q);
    }
    for (let q = 0; q < qCount; q++) {
      const u = us[q];
      if (u === -2147483648) continue;
      const v = vs[q];
      const nr = map.get(`${u + 1},${v}`);
      if (nr !== undefined) {
        qR[q] = nr;
        neighborPairs++;
      }
      const nd = map.get(`${u},${v + 1}`);
      if (nd !== undefined) {
        qD[q] = nd;
        neighborPairs++;
      }
    }
  }

  if (neighborPairs === 0) return scores;

  // Reusable per-frame scratch buffers (zero heap allocation inside frame loop).
  const rArr = new Float32Array(qCount);
  const uxArr = new Float32Array(qCount);
  const uyArr = new Float32Array(qCount);
  const uzArr = new Float32Array(qCount);
  const tL = new Float32Array(qCount);
  const tR = new Float32Array(qCount);
  const tU = new Float32Array(qCount);
  const tD = new Float32Array(qCount);

  for (let f = 0; f < fCount; f++) {
    const row = f * qCount;
    const cIdx = f * 3;
    const cx = centers[cIdx];
    const cy = centers[cIdx + 1];
    const cz = centers[cIdx + 2];

    tL.fill(NaN);
    tR.fill(NaN);
    tU.fill(NaN);
    tD.fill(NaN);

    for (let q = 0; q < qCount; q++) {
      if (!valid[row + q]) {
        rArr[q] = 0;
        continue;
      }
      const pIdx = (row + q) * 3;
      const vx = tracks[pIdx] - cx;
      const vy = tracks[pIdx + 1] - cy;
      const vz = tracks[pIdx + 2] - cz;
      const r = Math.sqrt(vx * vx + vy * vy + vz * vz);
      if (r > 1e-6) {
        rArr[q] = r;
        const invR = 1 / r;
        uxArr[q] = vx * invR;
        uyArr[q] = vy * invR;
        uzArr[q] = vz * invR;
      } else {
        rArr[q] = 0;
      }
    }

    for (let q = 0; q < qCount; q++) {
      const rq = rArr[q];
      if (!(rq > 0)) continue;
      const p0Idx = (row + q) * 3;
      const p0x = tracks[p0Idx];
      const p0y = tracks[p0Idx + 1];
      const p0z = tracks[p0Idx + 2];
      const u0x = uxArr[q];
      const u0y = uyArr[q];
      const u0z = uzArr[q];

      const qr = qR[q];
      if (qr >= 0) {
        const rr = rArr[qr];
        if (rr > 0) {
          const umx = u0x + uxArr[qr];
          const umy = u0y + uyArr[qr];
          const umz = u0z + uzArr[qr];
          const umLen = Math.sqrt(umx * umx + umy * umy + umz * umz);
          if (umLen > EPS) {
            const p1Idx = (row + qr) * 3;
            const dpx = tracks[p1Idx] - p0x;
            const dpy = tracks[p1Idx + 1] - p0y;
            const dpz = tracks[p1Idx + 2] - p0z;
            const dr = Math.abs((dpx * umx + dpy * umy + dpz * umz) / umLen);
            const dlatSq = dpx * dpx + dpy * dpy + dpz * dpz - dr * dr;
            const dlat = dlatSq > 0 ? Math.sqrt(dlatSq) : 0;
            const rMin = rq < rr ? rq : rr;
            const minDenom = rMin * 1e-6;
            const tanVal = dr / (dlat > minDenom ? dlat : minDenom);
            tR[q] = tanVal;
            tL[qr] = tanVal;
          }
        }
      }

      const qd = qD[q];
      if (qd >= 0) {
        const rd = rArr[qd];
        if (rd > 0) {
          const umx = u0x + uxArr[qd];
          const umy = u0y + uyArr[qd];
          const umz = u0z + uzArr[qd];
          const umLen = Math.sqrt(umx * umx + umy * umy + umz * umz);
          if (umLen > EPS) {
            const p1Idx = (row + qd) * 3;
            const dpx = tracks[p1Idx] - p0x;
            const dpy = tracks[p1Idx + 1] - p0y;
            const dpz = tracks[p1Idx + 2] - p0z;
            const dr = Math.abs((dpx * umx + dpy * umy + dpz * umz) / umLen);
            const dlatSq = dpx * dpx + dpy * dpy + dpz * dpz - dr * dr;
            const dlat = dlatSq > 0 ? Math.sqrt(dlatSq) : 0;
            const rMin = rq < rd ? rq : rd;
            const minDenom = rMin * 1e-6;
            const tanVal = dr / (dlat > minDenom ? dlat : minDenom);
            tD[q] = tanVal;
            tU[qd] = tanVal;
          }
        }
      }
    }

    for (let q = 0; q < qCount; q++) {
      if (!(rArr[q] > 0)) continue;
      const aL = tL[q];
      const aR = tR[q];
      const hasL = aL === aL;
      const hasR = aR === aR;
      const sx = hasL && hasR ? (aL < aR ? aL : aR) : (hasL ? aL : (hasR ? aR : 0));

      const aU = tU[q];
      const aD = tD[q];
      const hasU = aU === aU;
      const hasD = aD === aD;
      const sy = hasU && hasD ? (aU < aD ? aU : aD) : (hasU ? aU : (hasD ? aD : 0));

      if (sx > 0 || sy > 0) {
        scores[row + q] = Math.sqrt(sx * sx + sy * sy);
      }
    }
  }

  return scores;
}

/**
 * Helper predicate for rendering or inspecting whether edge `(startIdx -> endIdx)`
 * touches a spatial flying-pixel / grazing-angle silhouette point.
 */
export function shouldFilterTrackEdgeByGrazing(grazingScores, startIdx, endIdx, enabled, tanThreshold) {
  if (!enabled || !grazingScores || !(tanThreshold > 0) || !Number.isFinite(tanThreshold)) return false;
  return grazingScores[startIdx] >= tanThreshold || grazingScores[endIdx] >= tanThreshold;
}
