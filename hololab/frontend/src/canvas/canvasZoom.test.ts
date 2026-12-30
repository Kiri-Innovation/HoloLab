import { describe, expect, it } from "vitest";
import {
  ABSOLUTE_MIN_ZOOM,
  DEFAULT_MIN_ZOOM,
  FIT_VIEW_PADDING,
  MIN_ZOOM_HEADROOM,
  computeDynamicMinZoom,
  type ZoomBoundsNode,
} from "./canvasZoom";

function makeNode(x: number, y: number, width = 220, height = 120, extra: Partial<ZoomBoundsNode> = {}): ZoomBoundsNode {
  return {
    position: { x, y },
    measured: { width, height },
    ...extra,
  };
}

describe("computeDynamicMinZoom", () => {
  it("keeps the default floor on empty, invalid, or small graphs", () => {
    expect(computeDynamicMinZoom([], { width: 800, height: 500 })).toBe(DEFAULT_MIN_ZOOM);
    expect(computeDynamicMinZoom([makeNode(0, 0)], { width: 0, height: 500 })).toBe(DEFAULT_MIN_ZOOM);
    expect(computeDynamicMinZoom([makeNode(0, 0)], { width: 800, height: 0 })).toBe(DEFAULT_MIN_ZOOM);
    expect(computeDynamicMinZoom([makeNode(0, 0), makeNode(300, 150)], { width: 800, height: 500 })).toBe(DEFAULT_MIN_ZOOM);
  });

  it("accounts for BOTH horizontal and vertical span (tall 124-node workflow case)", () => {
    // Mirrors real workflow f81c2aa5: x=-771..4860 (5631px), y=-160..11992 (12152px) in 748x442 viewport.
    const nodes = [
      makeNode(-771, -160, 220, 120),
      makeNode(4640, 11872, 220, 120),
    ];
    const vp = { width: 748, height: 442 };
    const minZoom = computeDynamicMinZoom(nodes, vp);
    const expectedFitY = (vp.height * (1 - 2 * FIT_VIEW_PADDING)) / 12152;
    const expectedFitX = (vp.width * (1 - 2 * FIT_VIEW_PADDING)) / 5631;
    const expectedFit = Math.min(expectedFitX, expectedFitY);

    // Must be strictly below fitZoom so fitView is unclamped and manual zoom-out still works.
    expect(minZoom).toBeLessThan(expectedFit);
    expect(minZoom).toBeLessThan(0.05);
    expect(minZoom).toBeCloseTo(expectedFit * MIN_ZOOM_HEADROOM, 5);
    expect(minZoom).toBeGreaterThan(ABSOLUTE_MIN_ZOOM);
  });

  it("accounts for very wide horizontal graphs as well", () => {
    const nodes = [
      makeNode(0, 0, 220, 120),
      makeNode(20_000, 100, 220, 120),
    ];
    const vp = { width: 800, height: 600 };
    const minZoom = computeDynamicMinZoom(nodes, vp);
    const expectedFitX = (vp.width * (1 - 2 * FIT_VIEW_PADDING)) / 20_220;
    expect(minZoom).toBeLessThan(expectedFitX);
    expect(minZoom).toBeCloseTo(expectedFitX * MIN_ZOOM_HEADROOM, 5);
  });

  it("enforces a robust positive absolute lower bound on extreme coordinates", () => {
    const extreme = [
      makeNode(-1_000_000, -1_000_000, 200, 100),
      makeNode(1_000_000, 1_000_000, 200, 100),
    ];
    const minZoom = computeDynamicMinZoom(extreme, { width: 800, height: 400 });
    expect(minZoom).toBe(ABSOLUTE_MIN_ZOOM);
    expect(minZoom).toBeGreaterThan(0);
    expect(Number.isFinite(minZoom)).toBe(true);
  });

  it("ignores hidden nodes and non-finite positions and falls back to default sizes when unmeasured", () => {
    const nodes: ZoomBoundsNode[] = [
      { position: { x: 0, y: 0 } },
      { position: { x: 0, y: 5000 } },
      { position: { x: 999_999, y: 999_999 }, hidden: true },
      { position: { x: Number.NaN, y: 100 } },
    ];
    const minZoom = computeDynamicMinZoom(nodes, { width: 800, height: 400 });
    const expectedFitY = (400 * (1 - 2 * FIT_VIEW_PADDING)) / 5120;
    expect(minZoom).toBeCloseTo(expectedFitY * MIN_ZOOM_HEADROOM, 5);
  });
});
