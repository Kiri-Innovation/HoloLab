import { useLayoutEffect, useMemo, useState } from "react";

export const DEFAULT_MIN_ZOOM = 0.5;
export const ABSOLUTE_MIN_ZOOM = 0.002;
export const FIT_VIEW_PADDING = 0.1;
export const MIN_ZOOM_HEADROOM = 0.75;
export const FALLBACK_NODE_WIDTH = 220;
export const FALLBACK_NODE_HEIGHT = 120;

export interface ZoomBoundsNode {
  hidden?: boolean;
  position: { x: number; y: number };
  width?: number;
  height?: number;
  initialWidth?: number;
  initialHeight?: number;
  measured?: { width?: number; height?: number };
}

export interface ViewportDimensions {
  width: number;
  height: number;
}

export interface DynamicMinZoomOptions {
  defaultMinZoom?: number;
  absoluteMinZoom?: number;
  padding?: number;
  headroom?: number;
}

function positiveFinite(value: number | undefined): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : undefined;
}

/**
 * Compute a dynamic minZoom so fitView and manual zoom-out (wheel / buttons)
 * can frame every visible node along BOTH axes, while preserving a positive
 * absolute floor so CSS transforms and pointer conversion stay well-conditioned.
 */
export function computeDynamicMinZoom(
  nodes: readonly ZoomBoundsNode[],
  viewport: ViewportDimensions,
  options?: DynamicMinZoomOptions,
): number {
  const defaultMin = options?.defaultMinZoom ?? DEFAULT_MIN_ZOOM;
  const absoluteMin = options?.absoluteMinZoom ?? ABSOLUTE_MIN_ZOOM;
  const padding = options?.padding ?? FIT_VIEW_PADDING;
  const headroom = options?.headroom ?? MIN_ZOOM_HEADROOM;

  if (!Number.isFinite(viewport.width) || !Number.isFinite(viewport.height)) return defaultMin;
  const usableWidth = viewport.width * (1 - 2 * padding);
  const usableHeight = viewport.height * (1 - 2 * padding);
  if (usableWidth <= 0 || usableHeight <= 0) return defaultMin;

  let xMin = Infinity;
  let xMax = -Infinity;
  let yMin = Infinity;
  let yMax = -Infinity;

  for (const node of nodes) {
    if (node.hidden) continue;
    const x = node.position?.x;
    const y = node.position?.y;
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
    const w =
      positiveFinite(node.measured?.width) ??
      positiveFinite(node.width) ??
      positiveFinite(node.initialWidth) ??
      FALLBACK_NODE_WIDTH;
    const h =
      positiveFinite(node.measured?.height) ??
      positiveFinite(node.height) ??
      positiveFinite(node.initialHeight) ??
      FALLBACK_NODE_HEIGHT;
    if (x < xMin) xMin = x;
    if (x + w > xMax) xMax = x + w;
    if (y < yMin) yMin = y;
    if (y + h > yMax) yMax = y + h;
  }

  const contentWidth = xMax - xMin;
  const contentHeight = yMax - yMin;
  if (
    !Number.isFinite(contentWidth) ||
    !Number.isFinite(contentHeight) ||
    contentWidth <= 0 ||
    contentHeight <= 0
  ) {
    return defaultMin;
  }

  const fitZoom = Math.min(usableWidth / contentWidth, usableHeight / contentHeight);
  const target = fitZoom * headroom;
  const clamped = Math.max(absoluteMin, Math.min(defaultMin, target));
  return Math.round(clamped * 1e6) / 1e6;
}

/**
 * Derive dynamic minZoom synchronously from the live ReactFlow container size
 * and current nodes without resetting the user's viewport.
 */
export function useDynamicMinZoom(
  container: HTMLElement | null,
  nodes: readonly ZoomBoundsNode[],
  options?: DynamicMinZoomOptions,
): number {
  const [viewport, setViewport] = useState<ViewportDimensions>({ width: 0, height: 0 });

  useLayoutEffect(() => {
    if (!container) {
      setViewport({ width: 0, height: 0 });
      return;
    }
    const measure = () => {
      const rect = container.getBoundingClientRect();
      const width = Math.round(rect.width);
      const height = Math.round(rect.height);
      setViewport((prev) => (prev.width === width && prev.height === height ? prev : { width, height }));
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(measure);
    ro.observe(container);
    return () => ro.disconnect();
  }, [container]);

  const defaultMinZoom = options?.defaultMinZoom;
  const absoluteMinZoom = options?.absoluteMinZoom;
  const padding = options?.padding;
  const headroom = options?.headroom;

  return useMemo(
    () =>
      computeDynamicMinZoom(nodes, viewport, {
        defaultMinZoom,
        absoluteMinZoom,
        padding,
        headroom,
      }),
    [nodes, viewport, defaultMinZoom, absoluteMinZoom, padding, headroom],
  );
}
