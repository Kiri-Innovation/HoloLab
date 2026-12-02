# Viewer fullscreen state

HoloLab exposes the state of each node result preview to its Viewer. Native
fullscreen and the in-page fallback both report `isFullscreen: true`.
Exiting with Escape or the exit control reports `false`. A Viewer can change
its own behavior without changing its URL or remounting its renderer.

## Pack and Type viewers

Load the same-origin SDK from the HoloLab frontend.

```js
import { subscribePreviewFullscreen } from '/viewer-preview.js';

const unsubscribe = subscribePreviewFullscreen(({ isFullscreen }) => {
  renderer.setFullscreen(isFullscreen);
});

// Call unsubscribe on teardown.
```

A new subscription receives the owning preview's current state, including
when the iframe finishes loading after fullscreen has already started.
Additional subscribers in the same document receive the last state. On an
older host where the SDK or handshake is unavailable, keep the normal
preview behavior. Packs that support older hosts can use a dynamic import
and handle its failure.

A nested Viewer can import the same SDK directly when every boundary to the
host is same-origin. It does not need a change to an existing timeline
relay. The host verifies the sender's origin and that the sender's actual
iframe belongs to the preview. Cross-origin frames and opaque-origin
sandboxed frames do not receive state. The SDK also checks the source
window, origin and subscription token in host replies.

The wire protocol uses `postMessage` type `hololab-viewer-context`, topic
`hololab:preview/fullscreen`, and `version: 1`. The SDK sends
`op: "subscribe"` or `op: "unsubscribe"` with a per-document token. The host
replies to that window with `op: "state"`, the matching token and
`payload: { isFullscreen: boolean }`. State belongs to the mounted
preview, not the canvas-wide [Viewer message bus](viewer-message-bus.md).
Sibling previews do not receive another preview's state.

## React viewers

Call `usePreviewIsFullscreen()` from `canvas/PreviewFullscreenContext`
under the shared result preview surface. It returns `false` outside a
fullscreen result preview. Pass this value to any renderer that needs it.
A renderer that ignores the state keeps its existing behavior.

## Built-in media

Image and video previews use the node proxy's `/_thumb/` and `/_preview/`
variants in the normal view. Fullscreen requests the original from the
same handle-backed proxy path, so the node's file authorization and Range
handling still apply. A failed original leaves the existing preview visible
with a message. A video handoff maps elapsed seconds from the start of the
same file and clamps a shorter variant's trailing encoding gap. Playback,
mute, volume, rate and matching subtitle selections are transferred.
