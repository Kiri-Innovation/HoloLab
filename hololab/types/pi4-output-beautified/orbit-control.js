/**
 * Shared orbit-focus, orbit-axis dolly, and SSAA-safe visible-point ray picking
 * helpers for the standalone `pi4-output-beautified` viewer.
 *
 * Mirrors the pure geometric contracts in HoloEngineRuntime (`computeOrbitFocusGoal`,
 * `stepOrbitFocusTransition`, `stepOrbitForwardBackward`) and matches the exact
 * WebGL point projection shader used by `preview.js`.
 */

export const DEFAULT_FOCUS_DURATION_MS = 280;
export const DEFAULT_MIN_FOCUS_DISTANCE = 0.015;
export const DEFAULT_MIN_ORBIT_RADIUS = 0.15;
export const DEFAULT_MAX_ORBIT_RADIUS = 250;
export const DEFAULT_MIN_PICK_DIAMETER_CSS_PX = 6;

const SHADER_CLIP_Z_SCALE = 1.00002;
const SHADER_CLIP_Z_BIAS = 0.004;

/**
 * Pure frame-rate-independent orbit forward/backward step for W/S and ArrowUp/ArrowDown:
 * - Forward (`step > 0`): shrinks `distance` first down to `effectiveMin = min(distance, minOrbitRadius)`
 *   while locking `target`; remaining forward travel pushes `position` and `target` together.
 * - Backward (`step < 0`): grows `distance` first up to `effectiveMax = max(distance, maxOrbitRadius)`
 *   while locking `target`; remaining backward travel pulls `position` and `target` together.
 */
export function stepOrbitForwardBackward({
  position,
  target,
  forward,
  distance,
  step,
  minOrbitRadius = DEFAULT_MIN_ORBIT_RADIUS,
  maxOrbitRadius = DEFAULT_MAX_ORBIT_RADIUS,
  hardMinDistance = DEFAULT_MIN_FOCUS_DISTANCE,
}) {
  if (!Array.isArray(position) || position.length !== 3 ||
      !Array.isArray(forward) || forward.length !== 3 ||
      !Number.isFinite(distance) || !Number.isFinite(step) || Math.abs(step) < 1e-12) {
    return null;
  }
  const fLen = Math.hypot(forward[0], forward[1], forward[2]);
  if (!(fLen > 1e-6)) return null;
  const fwd = [forward[0] / fLen, forward[1] / fLen, forward[2] / fLen];

  const floorDist = Number.isFinite(hardMinDistance) && hardMinDistance > 0
    ? hardMinDistance
    : DEFAULT_MIN_FOCUS_DISTANCE;
  const baseDist = Math.max(floorDist, distance);
  const baseTarget = Array.isArray(target) && target.length === 3
    ? [target[0], target[1], target[2]]
    : [
        position[0] + fwd[0] * baseDist,
        position[1] + fwd[1] * baseDist,
        position[2] + fwd[2] * baseDist,
      ];

  const nextPosition = [
    position[0] + fwd[0] * step,
    position[1] + fwd[1] * step,
    position[2] + fwd[2] * step,
  ];

  let nextDistance = baseDist;
  let targetShift = 0;

  if (step > 0) {
    const minThresh = Number.isFinite(minOrbitRadius) && minOrbitRadius > 0
      ? Math.min(baseDist, minOrbitRadius)
      : Math.min(baseDist, DEFAULT_MIN_ORBIT_RADIUS);
    const shrink = Math.min(step, Math.max(0, baseDist - minThresh));
    nextDistance = baseDist - shrink;
    targetShift = step - shrink;
  } else {
    const back = -step;
    const maxThresh = Number.isFinite(maxOrbitRadius) && maxOrbitRadius > 0
      ? Math.max(baseDist, maxOrbitRadius)
      : Infinity;
    const grow = Math.min(back, Math.max(0, maxThresh - baseDist));
    nextDistance = baseDist + grow;
    targetShift = -(back - grow);
  }

  const nextTarget = [
    baseTarget[0] + fwd[0] * targetShift,
    baseTarget[1] + fwd[1] * targetShift,
    baseTarget[2] + fwd[2] * targetShift,
  ];

  return {
    position: nextPosition,
    target: nextTarget,
    distance: nextDistance,
    targetMoved: Math.abs(targetShift) > 1e-12,
  };
}

/**
 * Pure geometric goal computation for orbiting around a newly picked target point.
 *
 * Preserves the camera's current viewing direction (`forward`) so camera translation is
 * purely lateral (screen-parallel pan) with zero rotation jump:
 * - `orbitRadius` is updated immediately to the target's depth along `forward`
 *   (clamped into `[minDistance, maxDistance]`).
 * - `endPos = target - forward * orbitRadius` places `target` at the exact center of the view
 *   in a stable orbit state once the smooth translation completes.
 */
export function computeOrbitFocusGoal(
  cameraPos,
  forward,
  target,
  minDistance = DEFAULT_MIN_FOCUS_DISTANCE,
  maxDistance = DEFAULT_MAX_ORBIT_RADIUS,
) {
  if (!Array.isArray(cameraPos) || cameraPos.length !== 3 ||
      !Array.isArray(forward) || forward.length !== 3 ||
      !Array.isArray(target) || target.length !== 3) {
    return null;
  }
  const fLen = Math.hypot(forward[0], forward[1], forward[2]);
  if (!(fLen > 1e-6)) return null;
  const fwd = [forward[0] / fLen, forward[1] / fLen, forward[2] / fLen];
  const dx = target[0] - cameraPos[0];
  const dy = target[1] - cameraPos[1];
  const dz = target[2] - cameraPos[2];
  if (!Number.isFinite(dx) || !Number.isFinite(dy) || !Number.isFinite(dz)) return null;

  const planeDistance = Math.abs(fwd[0] * dx + fwd[1] * dy + fwd[2] * dz);
  const rawDistance = planeDistance > 1e-6 ? planeDistance : Math.hypot(dx, dy, dz);
  const clampedMin = Number.isFinite(minDistance) && minDistance > 0 ? minDistance : DEFAULT_MIN_FOCUS_DISTANCE;
  const clampedMax = Number.isFinite(maxDistance) && maxDistance >= clampedMin ? maxDistance : Infinity;
  const orbitRadius = Math.max(clampedMin, Math.min(clampedMax, rawDistance));
  const endPos = [
    target[0] - fwd[0] * orbitRadius,
    target[1] - fwd[1] * orbitRadius,
    target[2] - fwd[2] * orbitRadius,
  ];
  return {
    orbitRadius,
    startPos: [cameraPos[0], cameraPos[1], cameraPos[2]],
    endPos,
    target: [target[0], target[1], target[2]],
  };
}

/**
 * Cubic ease-out step for smooth orbit-focus camera translation.
 */
export function stepOrbitFocusTransition(transition, deltaSec, nowMs = null) {
  if (!transition) return null;
  const durationMs = transition.durationMs > 0 ? transition.durationMs : DEFAULT_FOCUS_DURATION_MS;
  let elapsedMs;
  if (Number.isFinite(nowMs) && Number.isFinite(transition.startedAt)) {
    elapsedMs = Math.max(transition.elapsedMs ?? 0, nowMs - transition.startedAt);
  } else {
    const dtMs = Number.isFinite(deltaSec) && deltaSec > 0 ? deltaSec * 1000 : 0;
    elapsedMs = (transition.elapsedMs ?? 0) + dtMs;
  }
  const u = Math.min(1, elapsedMs / durationMs);
  const ease = 1 - Math.pow(1 - u, 3);
  const pos = [
    transition.startPos[0] + (transition.endPos[0] - transition.startPos[0]) * ease,
    transition.startPos[1] + (transition.endPos[1] - transition.startPos[1]) * ease,
    transition.startPos[2] + (transition.endPos[2] - transition.startPos[2]) * ease,
  ];
  return {
    elapsedMs,
    u,
    done: u >= 1,
    position: u >= 1 ? [...transition.endPos] : pos,
  };
}

/**
 * Map a browser client-space pointer coordinate into the Pi4 viewer's exact NDC,
 * drawing-buffer pixel coordinates, and world-space ray, accurately handling DPR,
 * SSAA / host render-scale supersampling, clamping, and parent CSS transforms.
 */
export function clientPointToPi4Ray(clientX, clientY, camera, viewport) {
  if (!camera || !viewport || !viewport.rect) return null;
  const { eye, right, up, forward } = camera;
  const { rect, fbWidth, fbHeight, aspect, verticalProjection } = viewport;
  if (!(rect.width > 0 && rect.height > 0 && fbWidth > 0 && fbHeight > 0 &&
        aspect > 0 && verticalProjection > 0)) {
    return null;
  }
  const x = clientX - rect.left;
  const y = clientY - rect.top;
  if (x < 0 || y < 0 || x > rect.width || y > rect.height) return null;

  const u = x / rect.width;
  const v = y / rect.height;
  const ndcX = 2 * u - 1;
  const ndcY = 1 - 2 * v;
  const clickFbX = u * fbWidth;
  const clickFbY = v * fbHeight;
  const scaleX = fbWidth / rect.width;
  const scaleY = fbHeight / rect.height;

  const rx = (ndcX * aspect) / verticalProjection;
  const ry = ndcY / verticalProjection;
  const dx = forward[0] + right[0] * rx + up[0] * ry;
  const dy = forward[1] + right[1] * rx + up[1] * ry;
  const dz = forward[2] + right[2] * rx + up[2] * ry;
  const len = Math.hypot(dx, dy, dz);
  if (!(len > 1e-6)) return null;

  return {
    ray: {
      origin: [eye[0], eye[1], eye[2]],
      direction: [dx / len, dy / len, dz / len],
    },
    ndcX,
    ndcY,
    clickFbX,
    clickFbY,
    scaleX,
    scaleY,
  };
}

/**
 * Pick the front-most visible point hit by the pointer ray across all currently enabled
 * point layers in `pi4-output-beautified`.
 *
 * Uses the exact vertex shader projection & clip-depth bounds (`1.00002 * depth - 0.004`),
 * prioritizes direct hits inside the rasterized point disc by smallest depth (matching WebGL
 * LEQUAL depth testing), and falls back to a 6 CSS px minimum pick diameter halo so distant
 * 1px points remain pickable under high-SSAA / scaled canvases while empty space returns null.
 */
export function pickVisiblePi4Point(pointLayers, clientX, clientY, camera, viewport, options = {}) {
  if (!Array.isArray(pointLayers) || pointLayers.length === 0) return null;
  const mapped = clientPointToPi4Ray(clientX, clientY, camera, viewport);
  if (!mapped) return null;

  const { eye, right, up, forward } = camera;
  const { fbWidth, fbHeight, aspect, verticalProjection, maxPointSize = 1024 } = viewport;
  const { clickFbX, clickFbY, scaleX, scaleY, ray } = mapped;

  const minPickDiameterCssPx = Number.isFinite(options.minPickDiameterCssPx) && options.minPickDiameterCssPx > 0
    ? options.minPickDiameterCssPx
    : DEFAULT_MIN_PICK_DIAMETER_CSS_PX;
  const focalPixels = 0.5 * verticalProjection * fbHeight;
  const minPickRadiusFb = 0.5 * minPickDiameterCssPx * Math.max(scaleX, scaleY);
  const eyeX = eye[0], eyeY = eye[1], eyeZ = eye[2];
  const fwdX = forward[0], fwdY = forward[1], fwdZ = forward[2];
  const rgtX = right[0], rgtY = right[1], rgtZ = right[2];
  const upX = up[0], upY = up[1], upZ = up[2];
  const vpOverAspect = verticalProjection / aspect;

  let best = null;

  for (let layerIndex = 0; layerIndex < pointLayers.length; layerIndex++) {
    const layer = pointLayers[layerIndex];
    if (!layer || !layer.positions || !(layer.count > 0) || !(layer.worldDiameter > 0)) continue;
    const positions = layer.positions;
    const start = Math.max(0, layer.start | 0);
    const end = Math.min(Math.floor(positions.length / 3), start + (layer.count | 0));
    const diameterFocal = layer.worldDiameter * focalPixels;

    for (let index = start; index < end; index++) {
      const base = index * 3;
      const px = positions[base];
      const py = positions[base + 1];
      const pz = positions[base + 2];
      if (!Number.isFinite(px) || !Number.isFinite(py) || !Number.isFinite(pz)) continue;

      const dx = px - eyeX;
      const dy = py - eyeY;
      const dz = pz - eyeZ;
      const depth = dx * fwdX + dy * fwdY + dz * fwdZ;
      if (!(depth > 0)) continue;

      const clipZ = SHADER_CLIP_Z_SCALE * depth - SHADER_CLIP_Z_BIAS;
      if (clipZ < -depth || clipZ > depth) continue;

      const ptNdcX = (vpOverAspect * (dx * rgtX + dy * rgtY + dz * rgtZ)) / depth;
      const ptNdcY = (verticalProjection * (dx * upX + dy * upY + dz * upZ)) / depth;
      if (ptNdcX < -1.15 || ptNdcX > 1.15 || ptNdcY < -1.15 || ptNdcY > 1.15) continue;

      const ptFbX = (ptNdcX * 0.5 + 0.5) * fbWidth;
      const ptFbY = (0.5 - ptNdcY * 0.5) * fbHeight;
      const dFbX = ptFbX - clickFbX;
      const dFbY = ptFbY - clickFbY;
      const distSqFb = dFbX * dFbX + dFbY * dFbY;

      const pointSizeFb = Math.max(1, Math.min(maxPointSize, diameterFocal / depth));
      const renderedRadiusFb = 0.5 * pointSizeFb;
      const pickRadiusFb = Math.max(renderedRadiusFb, minPickRadiusFb) * 1.1;
      if (distSqFb > pickRadiusFb * pickRadiusFb) continue;

      const directHit = distSqFb <= renderedRadiusFb * renderedRadiusFb ? 1 : 0;
      if (best) {
        if (directHit < best.directHit) continue;
        if (directHit === best.directHit) {
          if (directHit === 1) {
            if (depth > best.depth + 1e-6 || (Math.abs(depth - best.depth) <= 1e-6 && distSqFb >= best.distSqFb)) {
              continue;
            }
          } else {
            if (distSqFb > best.distSqFb + 1e-6 || (Math.abs(distSqFb - best.distSqFb) <= 1e-6 && depth >= best.depth)) {
              continue;
            }
          }
        }
      }

      best = {
        point: [px, py, pz],
        depth,
        index,
        layerIndex,
        directHit,
        distSqFb,
      };
    }
  }

  if (!best) return null;
  return {
    point: best.point,
    depth: best.depth,
    index: best.index,
    layerIndex: best.layerIndex,
    directHit: best.directHit === 1,
    distFb: Math.sqrt(best.distSqFb),
    ray,
  };
}
