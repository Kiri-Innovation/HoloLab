/**
 * Pure camera-sightline depth-jump detector for `pi4-output-beautified` tracks.
 *
 * Semantics:
 * - Never mutates `track_xyz` or `track_valid` (all valid 3D points stay intact).
 * - Never bridges or interpolates across broken edges.
 * - Evaluates each consecutive valid edge `(f -> f + 1, q)` strictly in per-frame
 *   camera-sightline coordinates so the score is:
 *     1. Invariant to uniform scene scale (`worldScale` / `metric_scale`),
 *     2. Invariant to global world-axis orientation (never uses global World-Z),
 *     3. Invariant to camera translation/rotation (projects world displacement `dP`
 *        onto the midpoint camera-to-point viewing ray rather than subtracting raw
 *        per-frame camera depths across moving camera centers),
 *     4. Resistant to smooth fast radial motion via local temporal velocity continuity
 *        (median absolute velocity discontinuity over surrounding valid edges).
 */

export const DEFAULT_Z_JUMP_THRESHOLD = 0.12;
export const DEFAULT_MAX_RAY_ANGLE_DEG = 10;
export const DEFAULT_TEMPORAL_HALF_WINDOW = 3;
const EPS = 1e-9;

/**
 * Compute per-edge sightline jump scores for all `(frames - 1) * queries` slots.
 *
 * An edge `(f -> f + 1, q)` at flat index `edgeIdx = f * queries + q` receives:
 * - `0` when either endpoint is invalid, crosses a segment boundary, has degenerate
 *   depth (`<= 1e-6`), or moves at an angle `> maxRayAngleDeg` away from the viewing ray.
 * - Otherwise `jumpScore = min(|rho_signed(f)|, median_{k in N(f)} |rho_signed(f) - rho_signed(k)|)`,
 *   where `rho_signed(f) = ((P_{f+1} - P_f) · u_mid) / min(r_f, r_{f+1})` is the
 *   dimensionless signed relative depth step along the midpoint viewing ray `u_mid`.
 *
 * @param {object} params
 * @param {number} params.frames
 * @param {number} params.queries
 * @param {Float32Array | number[]} params.tracks - `[frames, queries, 3]`
 * @param {Uint8Array | number[]} params.valid - `[frames, queries]`
 * @param {Float32Array | number[]} params.centers - `[frames, 3]` camera centers
 * @param {Uint32Array | number[]} [params.segments] - `[frames]` segment IDs
 * @param {number} [params.maxRayAngleDeg]
 * @param {number} [params.halfWindow]
 * @returns {Float32Array} Flat `(frames - 1) * queries` array of non-negative jump scores
 */
export function computeTrackEdgeJumpScores({
  frames,
  queries,
  tracks,
  valid,
  centers,
  segments = null,
  maxRayAngleDeg = DEFAULT_MAX_RAY_ANGLE_DEG,
  halfWindow = DEFAULT_TEMPORAL_HALF_WINDOW,
}) {
  const edgeFrames = Math.max(0, (frames | 0) - 1);
  const qCount = Math.max(0, queries | 0);
  const totalEdges = edgeFrames * qCount;
  const scores = new Float32Array(totalEdges);
  if (totalEdges === 0 || !tracks || !valid || !centers) return scores;

  const minCosTheta = Math.cos((maxRayAngleDeg * Math.PI) / 180);
  const halfWin = Math.max(0, halfWindow | 0);

  // Pass 1: compute signed relative sightline step `rhoSigned` and mark valid / ray-aligned edges.
  // Using NaN in `rhoSigned` marks invalid or cross-segment edges cleanly in one buffer.
  const rhoSigned = new Float32Array(totalEdges);
  const rayAligned = new Uint8Array(totalEdges);

  for (let f = 0; f < edgeFrames; f++) {
    const segBreak = segments ? segments[f] !== segments[f + 1] : false;
    const edgeRow = f * qCount;
    if (segBreak) {
      rhoSigned.fill(NaN, edgeRow, edgeRow + qCount);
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
    for (let q = 0; q < qCount; q++) {
      const eIdx = edgeRow + q;
      if (!valid[vRow0 + q] || !valid[vRow1 + q]) {
        rhoSigned[eIdx] = NaN;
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
        rhoSigned[eIdx] = NaN;
        continue;
      }

      const invR0 = 1 / r0;
      const invR1 = 1 / r1;
      const umx = v0x * invR0 + v1x * invR1;
      const umy = v0y * invR0 + v1y * invR1;
      const umz = v0z * invR0 + v1z * invR1;
      const umLen = Math.sqrt(umx * umx + umy * umy + umz * umz);
      if (!(umLen > EPS)) {
        rhoSigned[eIdx] = NaN;
        continue;
      }
      const invUm = 1 / umLen;
      const ux = umx * invUm;
      const uy = umy * invUm;
      const uz = umz * invUm;

      const dpx = p1x - p0x;
      const dpy = p1y - p0y;
      const dpz = p1z - p0z;
      const step3d = Math.sqrt(dpx * dpx + dpy * dpy + dpz * dpz);
      const dr = dpx * ux + dpy * uy + dpz * uz;
      const drAbs = Math.abs(dr);

      rhoSigned[eIdx] = dr / rMin;
      if (step3d > EPS && drAbs >= minCosTheta * step3d) {
        rayAligned[eIdx] = 1;
      }
    }
  }

  // Pass 2: for each ray-aligned edge, compute median absolute velocity discontinuity
  // against surrounding valid edges in `[f - halfWin .. f + halfWin] \ {f}` of the same segment.
  const maxNeighbors = halfWin * 2;
  const diffs = new Float64Array(Math.max(1, maxNeighbors));

  for (let f = 0; f < edgeFrames; f++) {
    const edgeRow = f * qCount;
    const fSeg = segments ? segments[f] : 0;
    const lo = Math.max(0, f - halfWin);
    const hi = Math.min(edgeFrames - 1, f + halfWin);

    for (let q = 0; q < qCount; q++) {
      const eIdx = edgeRow + q;
      if (!rayAligned[eIdx]) continue;
      const cur = rhoSigned[eIdx];
      const curAbs = Math.abs(cur);
      if (!(curAbs > 0)) continue;

      let count = 0;
      for (let k = lo; k <= hi; k++) {
        if (k === f) continue;
        if (segments && (segments[k] !== fSeg || segments[k + 1] !== fSeg)) continue;
        const nr = rhoSigned[k * qCount + q];
        if (!Number.isFinite(nr)) continue;
        // Inline insertion sort over <= 6 values (zero heap allocation).
        const d = Math.abs(cur - nr);
        let pos = count++;
        while (pos > 0 && diffs[pos - 1] > d) {
          diffs[pos] = diffs[pos - 1];
          pos--;
        }
        diffs[pos] = d;
      }

      if (count === 0) {
        scores[eIdx] = curAbs;
      } else {
        const mid = count >> 1;
        const med = (count & 1) ? diffs[mid] : 0.5 * (diffs[mid - 1] + diffs[mid]);
        scores[eIdx] = med < curAbs ? med : curAbs;
      }
    }
  }

  return scores;
}

/**
 * Helper predicate for rendering or inspecting whether edge `(edgeFrame -> edgeFrame + 1, query)`
 * should be broken under the current filter toggle and threshold.
 */
export function shouldBreakTrackEdge(jumpScores, edgeIdx, enabled, threshold) {
  if (!enabled || !jumpScores || !(threshold > 0)) return false;
  return jumpScores[edgeIdx] >= threshold;
}
