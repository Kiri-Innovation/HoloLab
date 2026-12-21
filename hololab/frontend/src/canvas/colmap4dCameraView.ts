import type { WorkflowViewerView } from '../api';
import { WORKFLOW_FACTORY_VIEW } from './workflowFactoryView';

export interface Colmap4dCameraBounds {
  center: number[];
  radius: number;
}

export interface Colmap4dCameraMessage {
  type: 'hololab-viewer-camera';
  managed: boolean;
  view: WorkflowViewerView;
  factory_view: WorkflowViewerView;
  has_default: boolean;
}

/**
 * Compute an auto-framed orbit camera from a COLMAP4D scene's camera bounds.
 * Used as the per-artifact factory view (and initial view when the workflow
 * has no saved default).
 */
export function buildColmap4dBoundsView(
  cameraBounds: Colmap4dCameraBounds | null | undefined,
): WorkflowViewerView | null {
  if (!cameraBounds || !Array.isArray(cameraBounds.center) || cameraBounds.center.length !== 3) {
    return null;
  }
  const radius = Number(cameraBounds.radius);
  if (!Number.isFinite(radius)) return null;
  return {
    v: 2,
    mode: 'orbit',
    yaw: 2.365,
    pitch: 0.485,
    fov: 60,
    orbitTarget: [...cameraBounds.center],
    orbitRadius: Math.max(0.2, radius) * 3,
  };
}

/**
 * Build the `hololab-viewer-camera` handshake payload for Colmap4DPreview.
 *
 * Respects HoloLab's workflow-wide default-view semantics:
 * - When a saved workflow default exists (`viewerView != null`), restore it
 *   instead of overwriting with scene auto-bounds, while still passing the
 *   scene's bounds view as `factory_view` for "重置默认视角".
 * - When no saved workflow default exists (`viewerView == null`), open at the
 *   scene's auto-bounds view (or `WORKFLOW_FACTORY_VIEW` fallback) with
 *   `has_default: false`.
 * - When the workflow view service is unavailable (`viewerViewManaged === false`),
 *   pass `managed: false` so standalone `ColmapUtil` retains its `localStorage`
 *   default without being overwritten.
 */
export function buildColmap4dCameraMessage(opts: {
  viewerView: WorkflowViewerView | null;
  viewerViewManaged: boolean;
  boundsView: WorkflowViewerView | null;
}): Colmap4dCameraMessage {
  const factoryView = opts.boundsView ?? WORKFLOW_FACTORY_VIEW;
  const hasDefault = opts.viewerView != null;
  return {
    type: 'hololab-viewer-camera',
    managed: opts.viewerViewManaged,
    view: opts.viewerView ?? factoryView,
    factory_view: factoryView,
    has_default: hasDefault,
  };
}

export function parseViewerCameraDefaultEvent(view: unknown): WorkflowViewerView | null {
  return view && typeof view === 'object' && !Array.isArray(view)
    ? (view as WorkflowViewerView)
    : null;
}
