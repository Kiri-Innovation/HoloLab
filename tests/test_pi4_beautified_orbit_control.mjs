import test from 'node:test';
import assert from 'node:assert/strict';
import {
  DEFAULT_FOCUS_DURATION_MS,
  DEFAULT_MAX_ORBIT_RADIUS,
  DEFAULT_MIN_FOCUS_DISTANCE,
  DEFAULT_MIN_ORBIT_RADIUS,
  clientPointToPi4Ray,
  computeOrbitFocusGoal,
  pickVisiblePi4Point,
  stepOrbitFocusTransition,
  stepOrbitForwardBackward,
} from '../hololab/types/pi4-output-beautified/orbit-control.js';

const baseCamera = {
  eye: [0, 0, -2],
  right: [1, 0, 0],
  up: [0, 1, 0],
  forward: [0, 0, 1],
};

test('computeOrbitFocusGoal updates distance to forward depth and produces pure lateral camera translation', () => {
  const camPos = [0, 0, -2.5];
  const forward = [0, 0, 1];
  const hit = [0.6, -0.35, -0.5]; // forward depth = 2.0

  const goal = computeOrbitFocusGoal(camPos, forward, hit);
  assert.ok(goal);
  assert.ok(Math.abs(goal.orbitRadius - 2.0) < 1e-12);
  assert.deepEqual(goal.target, [0.6, -0.35, -0.5]);
  assert.deepEqual(goal.startPos, [0, 0, -2.5]);
  assert.deepEqual(goal.endPos, [0.6, -0.35, -2.5]);

  // Displacement is strictly orthogonal to camera forward
  const disp = [
    goal.endPos[0] - goal.startPos[0],
    goal.endPos[1] - goal.startPos[1],
    goal.endPos[2] - goal.startPos[2],
  ];
  const alongForward = disp[0] * forward[0] + disp[1] * forward[1] + disp[2] * forward[2];
  assert.ok(Math.abs(alongForward) < 1e-12);

  // Smooth cubic ease-out transition progresses with zero frame-0 jump and exact final lock
  const tr = { ...goal, elapsedMs: 0, durationMs: DEFAULT_FOCUS_DURATION_MS };
  const s0 = stepOrbitFocusTransition(tr, 0);
  assert.deepEqual(s0.position, goal.startPos);
  assert.equal(s0.done, false);

  const sMid = stepOrbitFocusTransition({ ...tr, elapsedMs: 0 }, DEFAULT_FOCUS_DURATION_MS / 2000);
  assert.equal(sMid.done, false);
  assert.ok(Math.abs(sMid.position[0] - 0.6 * 0.875) < 1e-9);
  assert.ok(Math.abs(sMid.position[1] - (-0.35 * 0.875)) < 1e-9);
  assert.equal(sMid.position[2], -2.5);

  const sEnd = stepOrbitFocusTransition({ ...tr, elapsedMs: 200 }, 0.1);
  assert.equal(sEnd.done, true);
  assert.deepEqual(sEnd.position, goal.endPos);
  const reconTarget = [
    sEnd.position[0] + forward[0] * goal.orbitRadius,
    sEnd.position[1] + forward[1] * goal.orbitRadius,
    sEnd.position[2] + forward[2] * goal.orbitRadius,
  ];
  assert.deepEqual(reconTarget, goal.target);
});

test('clientPointToPi4Ray and pickVisiblePi4Point stay accurate across 3x SSAA and xyflow zoom', () => {
  // Canvas rendered at 2400x1800 (3x SSAA) displayed inside a 400x300 zoomed node at offset (120, 80)
  const viewport = {
    rect: { left: 120, top: 80, width: 400, height: 300 },
    fbWidth: 2400,
    fbHeight: 1800,
    aspect: 400 / 300,
    verticalProjection: 2.54,
    maxPointSize: 1024,
  };

  // Center click -> straight along +Z
  const centerRay = clientPointToPi4Ray(320, 230, baseCamera, viewport);
  assert.ok(centerRay);
  assert.equal(centerRay.scaleX, 6);
  assert.equal(centerRay.scaleY, 6);
  assert.ok(Math.abs(centerRay.ray.direction[0]) < 1e-12);
  assert.ok(Math.abs(centerRay.ray.direction[1]) < 1e-12);
  assert.ok(centerRay.ray.direction[2] > 0.999999999);

  // Outside canvas bounds -> null
  assert.equal(clientPointToPi4Ray(119, 230, baseCamera, viewport), null);
  assert.equal(clientPointToPi4Ray(521, 230, baseCamera, viewport), null);

  // Project an off-center point P = (0.35, -0.2, 0.0) (depth = 2.0 from eye z=-2)
  const pt = [0.35, -0.2, 0.0];
  const ndcX = (2.54 * 0.35) / ((400 / 300) * 2.0);
  const ndcY = (2.54 * -0.2) / 2.0;
  const clickX = 120 + (ndcX * 0.5 + 0.5) * 400;
  const clickY = 80 + (0.5 - ndcY * 0.5) * 300;

  // Put a deeper background point along the exact same screen ray (depth = 4.0)
  const backPt = [0.7, -0.4, 2.0];
  const positions = new Float32Array([...backPt, ...pt]);
  const layers = [{ positions, start: 0, count: 2, worldDiameter: 0.02 }];

  const hit = pickVisiblePi4Point(layers, clickX, clickY, baseCamera, viewport);
  assert.ok(hit);
  assert.equal(hit.index, 1, 'Front-most visible point must occlude deeper co-linear point');
  assert.deepEqual(hit.point.map((v) => Math.round(v * 1e6) / 1e6), pt);
  assert.equal(hit.directHit, true);

  // Clicking empty space far from all points -> null
  const miss = pickVisiblePi4Point(layers, 140, 100, baseCamera, viewport);
  assert.equal(miss, null);

  // Respects layer visibility (empty array = all layers unchecked -> null)
  assert.equal(pickVisiblePi4Point([], clickX, clickY, baseCamera, viewport), null);

  // Respects near/far clip plane (point behind camera or beyond depth=200 ignored)
  const clipped = new Float32Array([0, 0, -2.0005, 0, 0, 250]);
  assert.equal(
    pickVisiblePi4Point([{ positions: clipped, start: 0, count: 2, worldDiameter: 0.1 }], 320, 230, baseCamera, viewport),
    null,
  );
});

test('stepOrbitForwardBackward shrinks/grows orbit distance before pushing target and preserves close focus distance', () => {
  let pos = [0, 0, -1.0];
  let target = [0, 0, 0];
  let dist = 1.0;
  const fwd = [0, 0, 1];

  // Shrink above minOrbitRadius (1.0 -> 0.5 -> 0.2): target stays locked
  for (const step of [0.5, 0.3]) {
    const res = stepOrbitForwardBackward({ position: pos, target, forward: fwd, distance: dist, step });
    assert.equal(res.targetMoved, false);
    assert.deepEqual(res.target, [0, 0, 0]);
    assert.ok(Math.abs(res.distance - (dist - step)) < 1e-12);
    pos = res.position;
    target = res.target;
    dist = res.distance;
  }
  assert.ok(Math.abs(dist - 0.2) < 1e-12);

  // Cross DEFAULT_MIN_ORBIT_RADIUS (0.15) smoothly with step=0.15 -> shrink=0.05, push=0.10
  const cross = stepOrbitForwardBackward({ position: pos, target, forward: fwd, distance: dist, step: 0.15 });
  assert.equal(cross.targetMoved, true);
  assert.ok(Math.abs(cross.distance - DEFAULT_MIN_ORBIT_RADIUS) < 1e-12);
  assert.ok(Math.abs(cross.position[2] - (-0.05)) < 1e-12);
  assert.ok(Math.abs(cross.target[2] - 0.10) < 1e-12);
  assert.ok(Math.abs((cross.position[2] + cross.distance) - cross.target[2]) < 1e-12);

  // Starting closer than minOrbitRadius (e.g. close double-click at 0.06) never snaps distance up
  const closeRes = stepOrbitForwardBackward({
    position: [0, 0, -0.06],
    target: [0, 0, 0],
    forward: fwd,
    distance: 0.06,
    step: 0.04,
  });
  assert.ok(Math.abs(closeRes.distance - 0.06) < 1e-12);
  assert.ok(Math.abs(closeRes.target[2] - 0.04) < 1e-12);
  assert.ok(closeRes.distance >= DEFAULT_MIN_FOCUS_DISTANCE);

  // Backward travel grows distance cleanly while locking target up to DEFAULT_MAX_ORBIT_RADIUS
  const back = stepOrbitForwardBackward({
    position: cross.position,
    target: cross.target,
    forward: fwd,
    distance: cross.distance,
    step: -0.5,
  });
  assert.equal(back.targetMoved, false);
  assert.ok(Math.abs(back.distance - (DEFAULT_MIN_ORBIT_RADIUS + 0.5)) < 1e-12);
  assert.ok(Math.abs(back.target[2] - cross.target[2]) < 1e-12);
  assert.ok(back.distance <= DEFAULT_MAX_ORBIT_RADIUS);

  // Frame-rate independence across threshold
  const big = stepOrbitForwardBackward({ position: [0, 0, -0.4], target: [0, 0, 0], forward: fwd, distance: 0.4, step: 0.4 });
  let p = [0, 0, -0.4], t = [0, 0, 0], d = 0.4;
  for (let i = 0; i < 8; i++) {
    const r = stepOrbitForwardBackward({ position: p, target: t, forward: fwd, distance: d, step: 0.05 });
    p = r.position; t = r.target; d = r.distance;
  }
  assert.ok(Math.abs(d - big.distance) < 1e-12);
  assert.ok(Math.abs(p[2] - big.position[2]) < 1e-12);
  assert.ok(Math.abs(t[2] - big.target[2]) < 1e-12);
});
