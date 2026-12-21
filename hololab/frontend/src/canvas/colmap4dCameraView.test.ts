import { describe, expect, it } from 'vitest';
import {
  buildColmap4dBoundsView,
  buildColmap4dCameraMessage,
  parseViewerCameraDefaultEvent,
} from './colmap4dCameraView';
import { WORKFLOW_FACTORY_VIEW } from './workflowFactoryView';

describe('colmap4dCameraView', () => {
  it('prefers saved workflow default over auto-computed camera bounds and keeps bounds as factory_view', () => {
    const boundsView = buildColmap4dBoundsView({ center: [1, 2, 3], radius: 4 });
    const saved = {
      v: 2,
      mode: 'orbit',
      pos: [10, 20, 30],
      up: [0, 0, 1],
      yaw: 1.2,
      pitch: -0.3,
      fov: 55,
      orbitTarget: [0.5, 0.5, 0.5],
      orbitRadius: 9,
    };
    const msg = buildColmap4dCameraMessage({
      viewerView: saved,
      viewerViewManaged: true,
      boundsView,
    });
    expect(msg.type).toBe('hololab-viewer-camera');
    expect(msg.managed).toBe(true);
    expect(msg.has_default).toBe(true);
    expect(msg.view).toEqual(saved);
    expect(msg.factory_view).toEqual(boundsView);
  });

  it('uses auto-computed bounds view with has_default=false when no workflow default is saved', () => {
    const boundsView = buildColmap4dBoundsView({ center: [0, 0, 1], radius: 0.05 });
    expect(boundsView?.orbitRadius).toBeCloseTo(0.6); // max(0.2, 0.05) * 3
    const msg = buildColmap4dCameraMessage({
      viewerView: null,
      viewerViewManaged: true,
      boundsView,
    });
    expect(msg.managed).toBe(true);
    expect(msg.has_default).toBe(false);
    expect(msg.view).toEqual(boundsView);
    expect(msg.factory_view).toEqual(boundsView);
  });

  it('falls back to WORKFLOW_FACTORY_VIEW when cameraBounds is missing', () => {
    const msg = buildColmap4dCameraMessage({
      viewerView: null,
      viewerViewManaged: true,
      boundsView: null,
    });
    expect(msg.view).toEqual(WORKFLOW_FACTORY_VIEW);
    expect(msg.factory_view).toEqual(WORKFLOW_FACTORY_VIEW);
    expect(msg.has_default).toBe(false);
  });

  it('preserves unmanaged mode when workflow view service is unavailable', () => {
    const boundsView = buildColmap4dBoundsView({ center: [2, 3, 4], radius: 1 });
    const msg = buildColmap4dCameraMessage({
      viewerView: null,
      viewerViewManaged: false,
      boundsView,
    });
    expect(msg.managed).toBe(false);
    expect(msg.has_default).toBe(false);
  });

  it('parses viewer-camera-default payloads safely', () => {
    expect(parseViewerCameraDefaultEvent(null)).toBeNull();
    expect(parseViewerCameraDefaultEvent(undefined)).toBeNull();
    expect(parseViewerCameraDefaultEvent([1, 2, 3])).toBeNull();
    expect(parseViewerCameraDefaultEvent({ v: 2, mode: 'orbit' })).toEqual({ v: 2, mode: 'orbit' });
  });
});
