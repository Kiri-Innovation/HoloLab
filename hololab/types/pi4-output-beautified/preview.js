import {
  DEFAULT_FOCUS_DURATION_MS,
  DEFAULT_MAX_ORBIT_RADIUS,
  DEFAULT_MIN_FOCUS_DISTANCE,
  DEFAULT_MIN_ORBIT_RADIUS,
  computeOrbitFocusGoal,
  pickVisiblePi4Point,
  stepOrbitFocusTransition,
  stepOrbitForwardBackward,
} from "./orbit-control.js";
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
} from "./track-filter.js";

const byId = (id) => document.getElementById(id);
const canvas = byId("point-cloud");
const status = byId("viewer-status");
const timeline = byId("timeline");
const play = byId("play");
const follow = byId("follow-view");
const reset = byId("reset-view");
const pointSize = byId("point-size");
const pointSizeToggle = byId("point-size-toggle");
const pointSizePanel = byId("point-size-panel");
const pointSizeDismiss = byId("point-size-dismiss");
const layers = ["cloud", "frame", "tracks", "cameras"].map((name) => byId("show-" + name));
const tracksCountLabel = byId("tracks-count");
const tracksBadge = byId("tracks-badge");
const tracksModeSampledBtn = byId("tracks-mode-sampled");
const tracksModeAllBtn = byId("tracks-mode-all");
const breakDepthJumps = byId("break-depth-jumps");
const depthJumpThreshold = byId("depth-jump-threshold");
const depthJumpValue = byId("depth-jump-value");
const filterGrazingEdges = byId("filter-grazing-edges");
const grazingAngleThreshold = byId("grazing-angle-threshold");
const grazingAngleValue = byId("grazing-angle-value");
const pointSizeMultiplier = 0.75;
const verticalProjection = 2.54;
// Calibrate the world diameter to the old point scale at a reference height of 256 px.
const pointDiameterUnit = 2.3 / (verticalProjection * 0.5 * 256);

const add = (a, b) => a.map((value, axis) => value + b[axis]);
const scale = (a, factor) => a.map((value) => value * factor);
const subtract = (a, b) => add(a, scale(b, -1));
const dot = (a, b) => a.reduce((sum, value, axis) => sum + value * b[axis], 0);
const cross = ([x, y, z], [u, v, w]) => [y * w - z * v, z * u - x * w, x * v - y * u];
const unit = (a) => scale(a, 1 / (Math.hypot(...a) || 1));

function sibling(base, name) {
  if (typeof name !== "string" || !/^[\w.-]+$/.test(name) || name === "." || name === "..") {
    throw new Error("Invalid scene member");
  }
  const url = new URL(base, location.origin);
  if (url.origin !== location.origin || !url.pathname.startsWith("/proxy/")) {
    throw new Error("Invalid artifact URL");
  }
  url.pathname = url.pathname.replace(/\/$/, "") + "/" + encodeURIComponent(name);
  return url;
}

async function request(url, signal) {
  const response = await fetch(url, { signal, redirect: "error" });
  if (!response.ok) throw new Error("Scene request failed (" + response.status + ")");
  return response;
}

async function loadScene(base, signal) {
  const manifest = await (await request(sibling(base, "scene.json"), signal)).json();
  const { frames, data } = manifest;
  if (manifest.format !== "pi4_web_scene_v1" || data?.compression !== "gzip"
      || !Number.isSafeInteger(frames) || frames < 1) {
    throw new Error("Unsupported scene manifest");
  }
  const response = await request(sibling(base, data.file), signal);
  const bytes = await new Response(response.body.pipeThrough(new DecompressionStream("gzip"))).arrayBuffer();
  if (bytes.byteLength !== data.bytes) throw new Error("Invalid scene binary length");
  function array(name, dtype, Type, shape) {
    const spec = data.arrays?.[name];
    const count = shape.reduce((total, length) => total * length, 1);
    if (!spec || spec.dtype !== dtype || String(spec.shape) !== String(shape)
        || !Number.isSafeInteger(spec.offset) || spec.offset < 0
        || spec.bytes !== count * Type.BYTES_PER_ELEMENT
        || spec.offset + spec.bytes > bytes.byteLength) {
      throw new Error("Invalid scene array " + name);
    }
    // Slice also supports valid packed exports with unaligned offsets.
    return new Type(bytes.slice(spec.offset, spec.offset + spec.bytes));
  }
  const offsets = array("frame_offsets", "<u4", Uint32Array, [frames + 1]);
  if (offsets[0] !== 0 || offsets.some((value, index) => index > 0 && value < offsets[index - 1])) {
    throw new Error("Invalid frame offsets");
  }
  const timestamps = array("timestamps", "<f8", Float64Array, [frames]);
  if (timestamps[0] !== 0 || !(manifest.duration > timestamps[frames - 1])
      || timestamps.some((value, index) => !Number.isFinite(value) || (index > 0 && value <= timestamps[index - 1]))) {
    throw new Error("Invalid scene timeline");
  }
  const framePoints = offsets[frames];
  const queries = manifest.queries ?? 0;
  const centers = array("camera_centers", "<f4", Float32Array, [frames, 3]);
  const segments = array("segments", "<u4", Uint32Array, [frames]);
  const tracks = queries ? array("track_xyz", "<f4", Float32Array, [frames, queries, 3]) : [];
  const valid = queries ? array("track_valid", "|u1", Uint8Array, [frames, queries]) : [];
  const queryUv = queries && data.arrays?.query_uv
    ? array("query_uv", "<f4", Float32Array, [queries, 2])
    : null;
  const filterStart = performance.now();
  const trackEdgeJumpScores = queries && frames > 1
    ? computeTrackEdgeJumpScores({ frames, queries, tracks, valid, centers, segments, timestamps })
    : null;
  const trackJumpPrecomputeMs = performance.now() - filterStart;
  const grazingStart = performance.now();
  let trackPointGrazingScores = null;
  let trackGrazingSource = "none";
  if (queries && data.arrays?.track_grazing) {
    trackPointGrazingScores = array("track_grazing", "<f4", Float32Array, [frames, queries]);
    trackGrazingSource = "precomputed";
  } else if (queries && queryUv) {
    trackPointGrazingScores = computeTrackPointGrazingScores({
      frames, queries, tracks, valid, centers, queryUv,
    });
    trackGrazingSource = "query_uv";
  }
  const trackGrazingPrecomputeMs = performance.now() - grazingStart;
  const sampledTrackIndices = selectSampledTrackIndices(
    queries,
    DEFAULT_MAX_TRACKS,
    DEFAULT_TRACK_SAMPLE_SEED,
  );
  return {
    manifest,
    offsets,
    timestamps,
    xyz: array("xyz", "<f4", Float32Array, [manifest.points, 3]),
    rgb: array("rgb", "|u1", Uint8Array, [manifest.points, 3]),
    frameXYZ: array("frame_xyz", "<f4", Float32Array, [framePoints, 3]),
    frameRGB: array("frame_rgb", "|u1", Uint8Array, [framePoints, 3]),
    centers,
    frustums: array("camera_frustums", "<f4", Float32Array, [frames, 5, 3]),
    segments,
    tracks,
    valid,
    queryUv,
    sampledTrackIndices,
    trackEdgeJumpScores,
    trackJumpPrecomputeMs,
    trackPointGrazingScores,
    trackGrazingPrecomputeMs,
    trackGrazingSource,
  };
}

function makeRenderer() {
  const gl = canvas.getContext("webgl", { antialias: true });
  if (!gl) throw new Error("WebGL unavailable");
  function shader(type, source) {
    const compiled = gl.createShader(type);
    gl.shaderSource(compiled, source);
    gl.compileShader(compiled);
    if (!gl.getShaderParameter(compiled, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(compiled));
    return compiled;
  }
  const program = gl.createProgram();
  gl.attachShader(program, shader(gl.VERTEX_SHADER, `
    attribute vec3 position, color;
    uniform vec3 eye, right, up, forward;
    uniform float aspect, worldDiameter, focalPixels;
    varying vec3 rgb;
    void main() {
      vec3 delta = position - eye;
      float depth = dot(delta, forward);
      gl_Position = vec4(${verticalProjection} * dot(delta, right) / aspect,
                         ${verticalProjection} * dot(delta, up), 1.00002 * depth - 0.004, depth);
      gl_PointSize = depth > 0.0 ? worldDiameter * focalPixels / depth : 1.0;
      rgb = color;
    }
  `));
  gl.attachShader(program, shader(gl.FRAGMENT_SHADER, `
    precision mediump float;
    uniform bool points;
    varying vec3 rgb;
    void main() {
      if (points && distance(gl_PointCoord, vec2(0.5)) > 0.5) discard;
      gl_FragColor = vec4(rgb, 1.0);
    }
  `));
  gl.linkProgram(program);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(program));
  gl.useProgram(program);
  gl.enable(gl.DEPTH_TEST);
  gl.depthFunc(gl.LEQUAL);
  gl.clearColor(0.055, 0.082, 0.118, 1);
  const uniform = Object.fromEntries(
    ["eye", "right", "up", "forward", "aspect", "worldDiameter", "focalPixels", "points"]
      .map((name) => [name, gl.getUniformLocation(program, name)]),
  );
  const position = gl.getAttribLocation(program, "position");
  const color = gl.getAttribLocation(program, "color");
  const viewportLimits = gl.getParameter(gl.MAX_VIEWPORT_DIMS);
  const pointSizeRange = gl.getParameter(gl.ALIASED_POINT_SIZE_RANGE);
  const maxPointSize = pointSizeRange?.[1] > 0 ? pointSizeRange[1] : 1024;
  const maxSide = Math.min(4096, gl.getParameter(gl.MAX_RENDERBUFFER_SIZE));
  const maxPixels = 4 * 1024 * 1024;
  let pixelRatio, aspect = 1;
  const lineBuffer = gl.createBuffer();
  const sceneBuffers = [];
  function buffer(data) {
    const result = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, result);
    gl.bufferData(gl.ARRAY_BUFFER, data, gl.STATIC_DRAW);
    sceneBuffers.push(result);
    return result;
  }
  function attribute(location, source, type, normalized) {
    gl.bindBuffer(gl.ARRAY_BUFFER, source);
    gl.enableVertexAttribArray(location);
    gl.vertexAttribPointer(location, 3, type, normalized, 0, 0);
  }
  return {
    upload(scene) {
      for (const existing of sceneBuffers.splice(0)) gl.deleteBuffer(existing);
      scene.cloudBuffers = [buffer(scene.xyz), buffer(scene.rgb)];
      scene.frameBuffers = [buffer(scene.frameXYZ), buffer(scene.frameRGB)];
    },
    resize(scale) {
      const cssWidth = Math.max(1, canvas.clientWidth);
      const cssHeight = Math.max(1, canvas.clientHeight);
      const requested = (window.devicePixelRatio || 1) * scale;
      const ratio = Math.min(requested,
        Math.min(maxSide, viewportLimits[0]) / cssWidth,
        Math.min(maxSide, viewportLimits[1]) / cssHeight,
        Math.sqrt(maxPixels / (cssWidth * cssHeight)));
      const round = ratio < requested ? Math.floor : Math.round;
      const width = Math.max(1, round(cssWidth * ratio));
      const height = Math.max(1, round(cssHeight * ratio));
      const sizeChanged = canvas.width !== width || canvas.height !== height;
      const changed = sizeChanged || pixelRatio !== ratio || aspect !== cssWidth / cssHeight;
      if (canvas.width !== width) canvas.width = width;
      if (canvas.height !== height) canvas.height = height;
      if (sizeChanged) gl.viewport(0, 0, gl.drawingBufferWidth, gl.drawingBufferHeight);
      pixelRatio = ratio;
      aspect = cssWidth / cssHeight;
      return changed;
    },
    begin({ eye, right, up, forward }) {
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
      gl.uniform3fv(uniform.eye, eye);
      gl.uniform3fv(uniform.right, right);
      gl.uniform3fv(uniform.up, up);
      gl.uniform3fv(uniform.forward, forward);
      gl.uniform1f(uniform.aspect, aspect);
      // Drawing-buffer height already incorporates DPR and workflow canvas zoom.
      gl.uniform1f(uniform.focalPixels, 0.5 * verticalProjection * gl.drawingBufferHeight);
    },
    points(buffers, start, count, diameter) {
      gl.uniform1i(uniform.points, 1);
      gl.uniform1f(uniform.worldDiameter, diameter);
      attribute(position, buffers[0], gl.FLOAT, false);
      attribute(color, buffers[1], gl.UNSIGNED_BYTE, true);
      gl.drawArrays(gl.POINTS, start, count);
    },
    lines(vertices, rgb) {
      gl.uniform1i(uniform.points, 0);
      const data = vertices instanceof Float32Array ? vertices : new Float32Array(vertices);
      gl.bindBuffer(gl.ARRAY_BUFFER, lineBuffer);
      gl.bufferData(gl.ARRAY_BUFFER, data, gl.DYNAMIC_DRAW);
      attribute(position, lineBuffer, gl.FLOAT, false);
      gl.disableVertexAttribArray(color);
      gl.vertexAttrib3fv(color, rgb);
      gl.drawArrays(gl.LINES, 0, data.length / 3);
    },
    viewportMetrics() {
      return {
        fbWidth: gl.drawingBufferWidth || canvas.width,
        fbHeight: gl.drawingBufferHeight || canvas.height,
        aspect,
        verticalProjection,
        maxPointSize,
      };
    },
  };
}

let renderer, scene, baseUrl, controller;
let hostScale;
let resizeFrame = null;
let frame = 0;
let trackScopeMode = "sampled";
let trackLineScratch = new Float32Array(0);
let lastTrackBuildMs = 0;
let playing = false;
let animation = 0;
let target, distance, yaw, pitch, orbitBasis;
let focusTransition = null;
let focusFrame = null;
const DRAG_THRESHOLD_PX = 5;
const RECENT_DRAG_WINDOW_MS = 250;
let lastDragAt = -Infinity;

function orbitOrientation() {
  const offset = add(
    scale(orbitBasis.outward, Math.cos(yaw) * Math.cos(pitch)),
    add(scale(orbitBasis.right, Math.sin(yaw) * Math.cos(pitch)), scale(orbitBasis.up, Math.sin(pitch))),
  );
  const forward = scale(offset, -1);
  const right = unit(cross(forward, orbitBasis.up));
  return { offset, right, up: cross(right, forward), forward };
}

function cancelFocusTransition(syncTargetToCamera = true) {
  if (!focusTransition) return false;
  const active = focusTransition;
  focusTransition = null;
  if (focusFrame !== null) {
    cancelAnimationFrame(focusFrame);
    focusFrame = null;
  }
  if (syncTargetToCamera && orbitBasis) {
    const { forward } = orbitOrientation();
    target = add(active.currentPos, scale(forward, distance));
  }
  return true;
}

function tickFocusTransition(now) {
  focusFrame = null;
  if (!scene || !focusTransition) return;
  const step = stepOrbitFocusTransition(focusTransition, 0, now);
  if (!step) {
    focusTransition = null;
    return;
  }
  focusTransition.elapsedMs = step.elapsedMs;
  focusTransition.currentPos = step.position;
  if (step.done) {
    target = [...focusTransition.target];
    distance = focusTransition.orbitRadius;
    focusTransition = null;
  }
  render();
  if (focusTransition) {
    focusFrame = requestAnimationFrame(tickFocusTransition);
  }
}

function startOrbitFocusTransition(hitPoint, durationMs = DEFAULT_FOCUS_DURATION_MS) {
  const cam = cameraForTranslation();
  const goal = computeOrbitFocusGoal(
    cam.eye,
    cam.forward,
    hitPoint,
    DEFAULT_MIN_FOCUS_DISTANCE,
    DEFAULT_MAX_ORBIT_RADIUS,
  );
  if (!goal) return false;

  // Immediately update orbit target and distance to the picked hit point.
  target = [...goal.target];
  distance = goal.orbitRadius;

  const moveDist = Math.hypot(
    goal.endPos[0] - goal.startPos[0],
    goal.endPos[1] - goal.startPos[1],
    goal.endPos[2] - goal.startPos[2],
  );
  if (focusFrame !== null) {
    cancelAnimationFrame(focusFrame);
    focusFrame = null;
  }
  if (moveDist < 1e-6) {
    focusTransition = null;
    render();
    return true;
  }

  focusTransition = {
    startPos: goal.startPos,
    endPos: goal.endPos,
    currentPos: [...goal.startPos],
    target: goal.target,
    orbitRadius: goal.orbitRadius,
    startedAt: performance.now(),
    elapsedMs: 0,
    durationMs: durationMs > 0 ? durationMs : DEFAULT_FOCUS_DURATION_MS,
  };
  render();
  focusFrame = requestAnimationFrame(tickFocusTransition);
  return true;
}

function resetOrbit() {
  cancelFocusTransition(false);
  const bounds = scene.manifest.viewBounds ?? scene.manifest.bounds;
  target = scale(add(bounds.min, bounds.max), 0.5);
  distance = Math.max(0.1, Math.hypot(...subtract(bounds.max, bounds.min)) * 1.5);
  const { forward, right, up } = capturedCamera(0);
  orbitBasis = { outward: scale(forward, -1), right, up };
  yaw = 0.17;
  pitch = 0.15;
  follow.setAttribute("aria-pressed", "false");
}

function orbitCamera() {
  const { offset, right, up, forward } = orbitOrientation();
  const eye = focusTransition ? focusTransition.currentPos : add(target, scale(offset, distance));
  return { eye, right, up, forward };
}

function cameraPoint(frameIndex, corner) {
  const start = frameIndex * 15 + corner * 3;
  return Array.from(scene.frustums.subarray(start, start + 3));
}

function capturedCamera(index) {
  const eye = cameraPoint(index, 0);
  const corners = [1, 2, 3, 4].map((corner) => cameraPoint(index, corner));
  const forward = unit(subtract(scale(corners.reduce(add), 0.25), eye));
  const horizontal = subtract(corners[1], corners[0]);
  const up = unit(cross(horizontal, forward));
  const right = cross(forward, up);
  return { eye, right, up, forward };
}

function cameraForTranslation() {
  cancelFocusTransition(true);
  if (follow.getAttribute("aria-pressed") === "false") return orbitCamera();
  const camera = capturedCamera(frame);
  const { eye, right, up, forward } = camera;
  orbitBasis = { outward: scale(forward, -1), right, up };
  yaw = pitch = 0;
  target = add(eye, scale(forward, distance));
  follow.setAttribute("aria-pressed", "false");
  return camera;
}

function currentPointDiameter() {
  return pointDiameterUnit * pointSizeMultiplier * pointSize.valueAsNumber * (scene.manifest.pointScale ?? 1);
}

function visiblePointLayers() {
  const diameter = currentPointDiameter();
  const result = [];
  if (layers[0].checked && scene.manifest.points > 0) {
    result.push({ positions: scene.xyz, start: 0, count: scene.manifest.points, worldDiameter: diameter });
  }
  if (layers[1].checked) {
    const start = scene.offsets[frame];
    const count = scene.offsets[frame + 1] - start;
    if (count > 0) {
      result.push({ positions: scene.frameXYZ, start, count, worldDiameter: diameter * 1.3 });
    }
  }
  return result;
}

function currentDepthJumpThreshold() {
  const value = depthJumpThreshold?.valueAsNumber;
  return Number.isFinite(value) && value > 0 ? value : DEFAULT_Z_JUMP_THRESHOLD;
}

function depthJumpFilterEnabled() {
  return Boolean(breakDepthJumps?.checked);
}

function currentGrazingAngleDeg() {
  const value = grazingAngleThreshold?.valueAsNumber;
  return Number.isFinite(value) && value > 0 && value < 90 ? value : DEFAULT_GRAZING_ANGLE_DEG;
}

function grazingFilterEnabled() {
  return Boolean(filterGrazingEdges?.checked);
}

function currentTrackScope() {
  const queries = scene?.manifest?.queries ?? 0;
  return resolveTrackScopeState({
    totalTracks: queries,
    mode: trackScopeMode,
    sampledIndices: scene?.sampledTrackIndices ?? null,
    maxTracks: DEFAULT_MAX_TRACKS,
  });
}

function trackLines() {
  const t0 = performance.now();
  const queries = scene.manifest.queries ?? 0;
  if (queries === 0 || frame <= 0) {
    lastTrackBuildMs = performance.now() - t0;
    return trackLineScratch.subarray(0, 0);
  }
  const scope = currentTrackScope();
  const activeIndices = scope.activeIndices;
  const activeCount = activeIndices ? activeIndices.length : queries;
  const jumpScores = scene.trackEdgeJumpScores;
  const filterEnabled = depthJumpFilterEnabled();
  const threshold = currentDepthJumpThreshold();
  const grazingScores = scene.trackPointGrazingScores;
  const grazingOn = grazingFilterEnabled();
  const grazingTan = grazingOn ? grazingAngleDegToTan(currentGrazingAngleDeg()) : Infinity;
  const startFrame = Math.max(1, frame - 11);
  const maxFloats = (frame - startFrame + 1) * activeCount * 6;
  if (trackLineScratch.length < maxFloats) {
    trackLineScratch = new Float32Array(maxFloats);
  }
  const tracks = scene.tracks;
  const valid = scene.valid;
  const segments = scene.segments;
  const curSeg = segments[frame];
  let out = 0;
  for (let index = startFrame; index <= frame; index++) {
    if (segments[index] !== curSeg || segments[index - 1] !== curSeg) continue;
    const endRow = index * queries;
    const startRow = endRow - queries;
    for (let i = 0; i < activeCount; i++) {
      const query = activeIndices ? activeIndices[i] : i;
      const start = startRow + query;
      const end = endRow + query;
      if (valid[start] && valid[end]
          && !shouldBreakTrackEdge(jumpScores, start, filterEnabled, threshold)
          && !shouldFilterTrackEdgeByGrazing(grazingScores, start, end, grazingOn, grazingTan)) {
        const s3 = start * 3;
        const e3 = end * 3;
        trackLineScratch[out++] = tracks[s3];
        trackLineScratch[out++] = tracks[s3 + 1];
        trackLineScratch[out++] = tracks[s3 + 2];
        trackLineScratch[out++] = tracks[e3];
        trackLineScratch[out++] = tracks[e3 + 1];
        trackLineScratch[out++] = tracks[e3 + 2];
      }
    }
  }
  lastTrackBuildMs = performance.now() - t0;
  return trackLineScratch.subarray(0, out);
}

function cameraLines() {
  const vertices = [];
  for (let index = 1; index < scene.manifest.frames; index++) {
    if (scene.segments[index] === scene.segments[index - 1]) {
      vertices.push(...scene.centers.subarray((index - 1) * 3, (index + 1) * 3));
    }
  }
  const edges = [[0, 1], [0, 2], [0, 3], [0, 4], [1, 2], [2, 3], [3, 4], [4, 1]];
  for (const [start, end] of edges) vertices.push(...cameraPoint(frame, start), ...cameraPoint(frame, end));
  return vertices;
}

function render() {
  if (!scene) return;
  renderer.begin(follow.getAttribute("aria-pressed") === "true" ? capturedCamera(frame) : orbitCamera());
  const diameter = currentPointDiameter();
  if (layers[0].checked) renderer.points(scene.cloudBuffers, 0, scene.manifest.points, diameter);
  if (layers[1].checked) {
    const start = scene.offsets[frame];
    renderer.points(scene.frameBuffers, start, scene.offsets[frame + 1] - start, diameter * 1.3);
  }
  if (layers[2].checked) renderer.lines(trackLines(), [0.98, 0.55, 0.25]);
  if (layers[3].checked) renderer.lines(cameraLines(), [0.42, 0.82, 1]);
}

canvas.__holoOrbitState = () => {
  if (!scene || !orbitBasis || !target) return null;
  const isFollow = follow.getAttribute("aria-pressed") === "true";
  const cam = isFollow ? capturedCamera(frame) : orbitCamera();
  return {
    target: [...target],
    distance,
    position: [...cam.eye],
    forward: [...cam.forward],
    right: [...cam.right],
    up: [...cam.up],
    yaw,
    pitch,
    follow: isFollow,
    frame,
    transitioning: focusTransition !== null,
  };
};

canvas.__holoTrackFilterState = () => {
  if (!scene) return null;
  const queries = scene.manifest.queries ?? 0;
  const scope = currentTrackScope();
  const activeIndices = scope.activeIndices;
  const activeCount = activeIndices ? activeIndices.length : queries;
  const jumpScores = scene.trackEdgeJumpScores;
  const enabled = depthJumpFilterEnabled();
  const threshold = currentDepthJumpThreshold();
  const grazingScores = scene.trackPointGrazingScores;
  const grazingEnabled = grazingFilterEnabled();
  const grazingAngleDeg = currentGrazingAngleDeg();
  const grazingTan = grazingEnabled ? grazingAngleDegToTan(grazingAngleDeg) : Infinity;
  let windowEdges = 0;
  let windowBrokenZ = 0;
  let windowBrokenGrazing = 0;
  let windowBroken = 0;
  for (let index = Math.max(1, frame - 11); index <= frame; index++) {
    if (scene.segments[index] !== scene.segments[frame] || scene.segments[index - 1] !== scene.segments[frame]) continue;
    for (let i = 0; i < activeCount; i++) {
      const query = activeIndices ? activeIndices[i] : i;
      const end = index * queries + query;
      const start = end - queries;
      if (scene.valid[start] && scene.valid[end]) {
        windowEdges++;
        const cutZ = shouldBreakTrackEdge(jumpScores, start, enabled, threshold);
        const cutG = shouldFilterTrackEdgeByGrazing(grazingScores, start, end, grazingEnabled, grazingTan);
        if (cutZ) windowBrokenZ++;
        if (cutG) windowBrokenGrazing++;
        if (cutZ || cutG) windowBroken++;
      }
    }
  }
  let totalBroken = 0;
  if (enabled && jumpScores) {
    for (let i = 0; i < jumpScores.length; i++) {
      if (jumpScores[i] >= threshold) totalBroken++;
    }
  }
  let totalGrazingPoints = 0;
  if (grazingEnabled && grazingScores) {
    for (let i = 0; i < grazingScores.length; i++) {
      if (grazingScores[i] >= grazingTan) totalGrazingPoints++;
    }
  }
  return {
    enabled,
    threshold,
    grazingEnabled,
    grazingAngleDeg,
    grazingSource: scene.trackGrazingSource ?? "none",
    precomputeMs: scene.trackJumpPrecomputeMs ?? 0,
    grazingPrecomputeMs: scene.trackGrazingPrecomputeMs ?? 0,
    trackBuildMs: lastTrackBuildMs,
    frames: scene.manifest.frames,
    queries,
    defaultMaxTracks: DEFAULT_MAX_TRACKS,
    trackScopeMode: scope.mode,
    totalTracks: scope.totalTracks,
    shownTracks: scope.shownTracks,
    sampled: scope.isSampled,
    sampledTrackPreviewIds: scene.sampledTrackIndices
      ? Array.from(scene.sampledTrackIndices.subarray(0, 16))
      : [],
    frame,
    windowEdges,
    windowBroken,
    windowBrokenZ,
    windowBrokenGrazing,
    windowRendered: windowEdges - windowBroken,
    totalBroken,
    totalGrazingPoints,
  };
};

function setFrame(value) {
  frame = Math.max(0, Math.min(scene.manifest.frames - 1, value));
  timeline.value = frame + 1;
  byId("frame-label").value = (frame + 1) + " / " + scene.manifest.frames;
  render();
}

function pause() {
  playing = false;
  cancelAnimationFrame(animation);
  play.textContent = "▶";
  play.setAttribute("aria-label", "Play");
}

function togglePlayback() {
  if (!scene) return;
  if (playing) {
    pause();
    return;
  }
  playing = true;
  play.textContent = "❚❚";
  play.setAttribute("aria-label", "Pause");
  const start = performance.now();
  const first = scene.timestamps[frame];
  function tick(now) {
    const time = (first + (now - start) / 1000) % scene.manifest.duration;
    let low = 0;
    let high = scene.timestamps.length;
    while (low < high) {
      const middle = Math.floor((low + high) / 2);
      if (scene.timestamps[middle] <= time) low = middle + 1;
      else high = middle;
    }
    const next = low - 1;
    if (next !== frame) setFrame(next);
    animation = requestAnimationFrame(tick);
  }
  animation = requestAnimationFrame(tick);
}

play.addEventListener("click", togglePlayback);
timeline.addEventListener("input", () => { pause(); setFrame(Number(timeline.value) - 1); });
function setPointSizeOpen(open, restoreFocus = true) {
  pointSizePanel.hidden = pointSizeDismiss.hidden = !open;
  pointSizeToggle.setAttribute("aria-expanded", String(open));
  if (open) pointSize.focus({ preventScroll: true });
  else if (restoreFocus) pointSizeToggle.focus({ preventScroll: true });
}
pointSizeToggle.addEventListener("click", () => setPointSizeOpen(pointSizePanel.hidden));
pointSizeDismiss.addEventListener("click", () => setPointSizeOpen(false));
window.addEventListener("blur", () => {
  if (!pointSizePanel.hidden) setPointSizeOpen(false, false);
});
window.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || pointSizePanel.hidden) return;
  event.preventDefault();
  event.stopPropagation();
  setPointSizeOpen(false);
}, { capture: true });
pointSize.addEventListener("input", () => {
  const value = pointSize.value + "×";
  byId("point-size-value").value = value;
  pointSize.setAttribute("aria-valuetext", value);
  render();
});
function syncTrackScopeUi() {
  const tracksOn = Boolean(layers[2]?.checked);
  const scope = currentTrackScope();
  const hasScene = Boolean(scene);
  const hasTracks = hasScene && scope.totalTracks > 0;
  const countText = hasScene
    ? `${scope.shownTracks.toLocaleString()} / ${scope.totalTracks.toLocaleString()}`
    : "";
  if (tracksCountLabel) {
    tracksCountLabel.textContent = countText;
  }
  if (tracksModeSampledBtn && tracksModeAllBtn) {
    tracksModeSampledBtn.textContent = `Sampled (${DEFAULT_MAX_TRACKS.toLocaleString()})`;
    tracksModeAllBtn.textContent = hasTracks
      ? `All (${scope.totalTracks.toLocaleString()})`
      : "All";
    tracksModeSampledBtn.disabled = !tracksOn || !hasTracks;
    tracksModeAllBtn.disabled = !tracksOn || !hasTracks;
    tracksModeSampledBtn.setAttribute("aria-pressed", String(scope.mode === "sampled"));
    tracksModeAllBtn.setAttribute("aria-pressed", String(scope.mode === "all"));
  }
  if (tracksBadge) {
    if (hasTracks && tracksOn) {
      const modeTag = scope.isSampled ? "Sampled" : "All";
      tracksBadge.textContent = `Tracks: ${countText} (${modeTag})`;
      tracksBadge.hidden = false;
    } else if (hasScene && scope.totalTracks === 0 && tracksOn) {
      tracksBadge.textContent = "Tracks: 0 / 0";
      tracksBadge.hidden = false;
    } else {
      tracksBadge.hidden = true;
    }
  }
}

function syncDepthJumpControls() {
  const tracksOn = Boolean(layers[2]?.checked);
  syncTrackScopeUi();
  if (breakDepthJumps && depthJumpThreshold) {
    breakDepthJumps.disabled = !tracksOn;
    depthJumpThreshold.disabled = !tracksOn || !breakDepthJumps.checked;
    if (depthJumpValue) {
      const pct = Math.round(currentDepthJumpThreshold() * 100) + "%";
      depthJumpValue.value = pct;
      depthJumpThreshold.setAttribute("aria-valuetext", pct);
    }
  }
  if (filterGrazingEdges && grazingAngleThreshold) {
    filterGrazingEdges.disabled = !tracksOn;
    grazingAngleThreshold.disabled = !tracksOn || !filterGrazingEdges.checked;
    if (grazingAngleValue) {
      const deg = Math.round(currentGrazingAngleDeg()) + "°";
      grazingAngleValue.value = deg;
      grazingAngleThreshold.setAttribute("aria-valuetext", deg);
    }
  }
}
for (const layer of layers) layer.addEventListener("change", () => {
  syncDepthJumpControls();
  render();
});
tracksModeSampledBtn?.addEventListener("click", () => {
  if (trackScopeMode === "sampled") return;
  trackScopeMode = "sampled";
  syncDepthJumpControls();
  render();
});
tracksModeAllBtn?.addEventListener("click", () => {
  if (trackScopeMode === "all") return;
  trackScopeMode = "all";
  syncDepthJumpControls();
  render();
});
breakDepthJumps?.addEventListener("change", () => {
  syncDepthJumpControls();
  render();
});
depthJumpThreshold?.addEventListener("input", () => {
  syncDepthJumpControls();
  render();
});
filterGrazingEdges?.addEventListener("change", () => {
  syncDepthJumpControls();
  render();
});
grazingAngleThreshold?.addEventListener("input", () => {
  syncDepthJumpControls();
  render();
});
syncDepthJumpControls();
reset.addEventListener("click", () => { resetOrbit(); render(); });
follow.addEventListener("click", () => {
  cancelFocusTransition(true);
  follow.setAttribute("aria-pressed", String(follow.getAttribute("aria-pressed") !== "true"));
  render();
});
// Type-owned frames in the current host don't receive set-render-scale.
// For a same-origin sandbox, subscribe only to the containing React Flow
// viewport. Its inline transform changes on both pan and zoom.
const iframe = window.frameElement;
const flowViewport = iframe?.closest(".react-flow__viewport");
function viewportScale() {
  const matrix = new DOMMatrixReadOnly(flowViewport.style.transform);
  return Math.hypot(matrix.a, matrix.b);
}

function resizeRenderer() {
  if (!renderer) return false;
  const visualScale = iframe?.offsetWidth
    ? iframe.getBoundingClientRect().width / iframe.offsetWidth : 1;
  const scale = hostScale ?? visualScale;
  return renderer.resize(scale > 0 ? scale : 1);
}

function scheduleResize() {
  if (resizeFrame !== null) return;
  resizeFrame = requestAnimationFrame(() => {
    resizeFrame = null;
    if (scene && resizeRenderer()) render();
  });
}

if (flowViewport) {
  let zoom = viewportScale();
  const observer = new MutationObserver(() => {
    const next = viewportScale();
    if (zoom === next) return;
    zoom = next;
    scheduleResize();
  });
  const observe = () => observer.observe(flowViewport, { attributes: true, attributeFilter: ["style"] });
  observe();
  window.addEventListener("pagehide", () => observer.disconnect());
  window.addEventListener("pageshow", () => {
    observe();
    scheduleResize();
  });
}
new ResizeObserver(scheduleResize).observe(canvas);

function watchDpr() {
  // The top-level media query also changes when moving the browser window
  // between displays with different pixel densities.
  const display = iframe?.ownerDocument.defaultView ?? window;
  let query;
  function update() {
    query?.removeEventListener("change", update);
    query = display.matchMedia(`(resolution: ${display.devicePixelRatio}dppx)`);
    query.addEventListener("change", update);
    scheduleResize();
  }
  function start() {
    display.addEventListener("resize", scheduleResize);
    update();
  }
  start();
  window.addEventListener("pagehide", () => {
    display.removeEventListener("resize", scheduleResize);
    query.removeEventListener("change", update);
  });
  window.addEventListener("pageshow", start);
}
watchDpr();

function canvasInteractive() {
  return scene && iframe?.closest("[data-viewer-interaction]")?.dataset.viewerInteraction !== "inactive";
}

let drag;
canvas.addEventListener("pointerdown", (event) => {
  if (!canvasInteractive() || drag || (event.button !== 0 && event.button !== 2)) return;
  cancelFocusTransition(true);
  drag = {
    id: event.pointerId,
    button: event.button,
    x: event.clientX,
    y: event.clientY,
    startX: event.clientX,
    startY: event.clientY,
    dragged: false,
  };
  canvas.focus({ preventScroll: true });
  canvas.setPointerCapture(event.pointerId);
});
canvas.addEventListener("pointermove", (event) => {
  if (!drag || drag.id !== event.pointerId || !canvas.hasPointerCapture(event.pointerId)) return;
  const buttonMask = drag.button === 2 ? 2 : 1;
  if (!canvasInteractive() || !(event.buttons & buttonMask)) {
    canvas.releasePointerCapture(event.pointerId);
    drag = null;
    return;
  }
  if (Math.abs(event.clientX - drag.startX) > DRAG_THRESHOLD_PX ||
      Math.abs(event.clientY - drag.startY) > DRAG_THRESHOLD_PX) {
    drag.dragged = true;
    lastDragAt = performance.now();
  }
  const dx = event.clientX - drag.x;
  const dy = event.clientY - drag.y;
  drag.x = event.clientX;
  drag.y = event.clientY;
  if (!dx && !dy) return;
  cancelFocusTransition(true);
  if (drag.button === 2 || event.shiftKey) {
    const { right, up } = cameraForTranslation();
    const step = distance / Math.max(1, canvas.clientHeight);
    target = add(target, add(scale(right, -dx * step), scale(up, dy * step)));
  } else {
    follow.setAttribute("aria-pressed", "false");
    yaw -= dx * 0.01;
    pitch = Math.max(-1.54, Math.min(1.54, pitch + dy * 0.01));
  }
  render();
});
for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
  canvas.addEventListener(type, (event) => {
    if (drag?.id === event.pointerId) drag = null;
  });
}
canvas.addEventListener("dblclick", (event) => {
  if (event.target !== canvas || event.button !== 0 || event.defaultPrevented || !canvasInteractive() || !renderer) return;
  if (drag?.dragged || (performance.now() - lastDragAt) < RECENT_DRAG_WINDOW_MS) return;
  const activeCamera = follow.getAttribute("aria-pressed") === "true" ? capturedCamera(frame) : orbitCamera();
  const rect = canvas.getBoundingClientRect();
  const hit = pickVisiblePi4Point(
    visiblePointLayers(),
    event.clientX,
    event.clientY,
    activeCamera,
    { rect, ...renderer.viewportMetrics() },
  );
  if (!hit) return;
  event.preventDefault();
  startOrbitFocusTransition(hit.point);
});
canvas.addEventListener("contextmenu", (event) => {
  if (canvasInteractive()) event.preventDefault();
});
canvas.addEventListener("wheel", (event) => {
  if (!scene) return;
  event.preventDefault();
  cancelFocusTransition(true);
  follow.setAttribute("aria-pressed", "false");
  const delta = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? canvas.clientHeight : 1);
  distance = Math.max(DEFAULT_MIN_FOCUS_DISTANCE, Math.min(DEFAULT_MAX_ORBIT_RADIUS, distance * Math.exp(delta * 0.001)));
  render();
}, { passive: false });
const movementCodes = new Set(["KeyW", "KeyA", "KeyS", "KeyD", "ArrowUp", "ArrowDown"]);
const movementKeys = new Set();
let movementFrame = null;
let movementTime = 0;

function canMoveWithKeys() {
  return canvasInteractive() && document.activeElement === canvas && document.hasFocus() && !document.hidden;
}

function stopMovement() {
  movementKeys.clear();
  cancelAnimationFrame(movementFrame);
  movementFrame = null;
}

function scheduleMovement() {
  const front = Number(movementKeys.has("KeyW") || movementKeys.has("ArrowUp"))
              - Number(movementKeys.has("KeyS") || movementKeys.has("ArrowDown"));
  const side = Number(movementKeys.has("KeyD")) - Number(movementKeys.has("KeyA"));
  if (!front && !side) {
    cancelAnimationFrame(movementFrame);
    movementFrame = null;
  } else if (movementFrame === null) {
    movementTime = performance.now();
    movementFrame = requestAnimationFrame(moveCamera);
  }
}

function moveCamera(now) {
  movementFrame = null;
  if (!canMoveWithKeys()) return stopMovement();
  const front = Number(movementKeys.has("KeyW") || movementKeys.has("ArrowUp"))
              - Number(movementKeys.has("KeyS") || movementKeys.has("ArrowDown"));
  const side = Number(movementKeys.has("KeyD")) - Number(movementKeys.has("KeyA"));
  if (!front && !side) return;
  const elapsed = Math.max(0, Math.min(0.05, (now - movementTime) / 1000));
  movementTime = now;
  const cam = cameraForTranslation();
  const baseSpeed = Math.max(DEFAULT_MIN_FOCUS_DISTANCE, distance) * 0.8;
  const norm = front && side ? Math.SQRT1_2 : 1;
  const stepDist = elapsed * baseSpeed * norm;
  if (front) {
    const res = stepOrbitForwardBackward({
      position: cam.eye,
      target,
      forward: cam.forward,
      distance,
      step: front * stepDist,
      minOrbitRadius: DEFAULT_MIN_ORBIT_RADIUS,
      maxOrbitRadius: DEFAULT_MAX_ORBIT_RADIUS,
      hardMinDistance: DEFAULT_MIN_FOCUS_DISTANCE,
    });
    if (res) {
      target = res.target;
      distance = res.distance;
    }
  }
  if (side) {
    target = add(target, scale(cam.right, side * stepDist));
  }
  render();
  movementFrame = requestAnimationFrame(moveCamera);
}

canvas.addEventListener("blur", stopMovement);
window.addEventListener("blur", stopMovement);
window.addEventListener("pagehide", () => {
  stopMovement();
  cancelFocusTransition(false);
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) stopMovement();
});
window.addEventListener("keyup", (event) => {
  if (movementKeys.delete(event.code)) scheduleMovement();
});
canvas.addEventListener("keydown", (event) => {
  if (event.ctrlKey || event.metaKey || event.altKey) {
    stopMovement();
    return;
  }
  if (movementCodes.has(event.code)) {
    if (!canMoveWithKeys()) return;
    event.preventDefault();
    cancelFocusTransition(true);
    if (!event.repeat) {
      movementKeys.add(event.code);
      scheduleMovement();
    }
    return;
  }
  if (!scene) return;
  if (event.code === "Space") togglePlayback();
  else if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
    pause();
    setFrame(frame + (event.key === "ArrowLeft" ? -1 : 1));
  } else return;
  event.preventDefault();
});

window.addEventListener("message", async (event) => {
  const message = event.data;
  if (parent === window || event.source !== parent || event.origin !== location.origin) return;
  if (message?.type === "set-render-scale" && Number.isFinite(message.scale) && message.scale > 0) {
    hostScale = message.scale;
    scheduleResize();
    return;
  }
  if (message?.type !== "hololab-viewer-state" || message.viewer_id !== "type-viewer") return;
  const url = message.history_url ?? message.frames?.at(-1)?.proxy_url;
  if (typeof url !== "string" || url === baseUrl) return;
  baseUrl = url;
  controller?.abort();
  controller = new AbortController();
  const { signal } = controller;
  pause();
  stopMovement();
  cancelFocusTransition(false);
  scene = null;
  trackScopeMode = "sampled";
  syncDepthJumpControls();
  const controls = [play, timeline, reset, follow];
  for (const control of controls) control.disabled = true;
  status.hidden = false;
  status.textContent = "Opening scene…";
  try {
    const loaded = await loadScene(url, signal);
    if (signal.aborted) return;
    renderer ??= makeRenderer();
    renderer.upload(loaded);
    scene = loaded;
    resizeRenderer();
    timeline.max = scene.manifest.frames;
    resetOrbit();
    syncDepthJumpControls();
    setFrame(0);
    for (const control of controls) control.disabled = false;
    status.hidden = true;
  } catch (error) {
    if (!signal.aborted) {
      scene = null;
      syncDepthJumpControls();
      status.textContent = error.message;
    }
  }
});
