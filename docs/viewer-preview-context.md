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

## Parallel preview

Use Command + click on a fullscreen button on macOS. On Windows and Linux,
Control or Meta + click selects the preview. Repeat the gesture to remove it.
Open two to four selected previews from the canvas toolbar. The desktop
layout uses two or three columns or a two-by-two grid. Narrow viewports
stack the cells so each embedded viewer has room for its controls. The
toolbar and Escape exit the group. The host keeps each Viewer in its
original DOM position and resizes its visible surface.

```ts
type PreviewState = { isFullscreen: boolean; isParallelPreview: boolean };
subscribePreviewState(onChange: (state: PreviewState) => void): () => void;
subscribePreviewFullscreen(onChange: (state: { isFullscreen: boolean }) => void): () => void;
```

```js
import { subscribePreviewState } from '/viewer-preview.js';

const stop = subscribePreviewState(({ isFullscreen, isParallelPreview }) => {
  renderer.setFullscreen(isFullscreen);
  renderer.setParallelPreview(isParallelPreview);
});
// Call stop() on teardown.
```

The private handshake supplies a snapshot after subscription, including
when a same-origin nested iframe subscribes after the group opens. Selected
viewers receive `{ isFullscreen: true, isParallelPreview: true }`. A viewer
in single fullscreen receives `{ isFullscreen: true, isParallelPreview: false }`.
A mounted viewer receives both fields set to false when it returns to the
canvas. A removed or navigated document loses its subscription. Siblings
outside the selection keep their own state. Wire version 1 has an optional
`isParallelPreview` boolean in the state payload. The new SDK defaults it
to false when talking to earlier hosts. The legacy callback still receives
exactly `{ isFullscreen }`. Standalone viewers can start with both flags
false while waiting for a host response.

React viewers can call `usePreviewIsParallel(): boolean` from
`canvas/PreviewFullscreenContext`. `usePreviewIsFullscreen(): boolean`
also returns true for a parallel cell.

## Video progress

```ts
connectVideoProgress(
  video: HTMLVideoElement,
  slider: HTMLInputElement,
  options?: { topic?: string }
): () => void;
```

```js
const { connectVideoProgress } = await import('/viewer-video.js');
const disconnect = connectVideoProgress(
  document.querySelector('video'),
  document.querySelector('input[type=range]'),
);
// Call disconnect() when replacing the elements or tearing down the viewer.
```

Install the SDK on a labeled range control. It binds the control to
that video's position and uses `hololab:video/progress` by default. Supply an
explicit namespaced topic to isolate a family of compatible video viewers.
The SDK uses the existing `connectViewerBus()` and the private preview state
subscription. A nested same-origin video needs the outer Pack to relay the
bus with `relayViewerBus(iframe)`. Outside the canvas the slider still
seeks locally. Older installations can catch an asset import failure and
keep their native controls.

The event is a finite number from 0 to 1. Recipients map it to their own
duration. A video grid counts as one participant with its existing shared
timeline (the maximum tile duration). The grid maintains its usual time
coordinates for its tiles. An ordinary Control + drag and every drag in a
parallel cell send progress. A plain ordinary drag and keyboard seeks stay
local. During a gesture sends are capped at 20 per second, plus the last
distinct position on completion or cancellation. The bus delivers live
events within one canvas and has no delivery receipts or event replay.
A mounted recipient keeps the latest position while it waits for media
to become seekable. Applying a remote position does not publish, play, or
pause. Playback ticks stay local. Model time and image frame indices keep
their existing controls and messages.
