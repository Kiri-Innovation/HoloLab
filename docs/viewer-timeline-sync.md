# Canvas viewer timeline sync

An active canvas viewer can scrub other participating viewers on the same canvas
with ⌘ and a primary mouse drag on its timeline. Host focus shields keep their
existing activation behavior. An inactive card still requires its usual activation
click. The modifier is sampled on each pointer update. Pressing ⌘ mid-drag starts
linking on the next update, and releasing it stops linking while local dragging
continues. A modifier click without movement remains local. Moving beyond the track clamps to either endpoint. Pointer release,
cancellation, and loss of capture end the gesture. The existing Gaussian pointer
capture and Chromium's native range drag keep the source in control across iframes.
The web modifier is Meta. Windows can reserve its corresponding key at the OS
level. Ctrl is left to existing controls.

On an activated FTGS PLY or SplaTV track, ⌘+wheel also shares the
resulting position when it changes. Ordinary wheel adjustments stay local.
The existing wheel focus and scrolling rules still apply. COLMAP4D and
LaGSplat can receive the seek, and their timeline controls use drag to send.

## Opt in from a viewer iframe

New viewers use the [canvas Viewer message bus](./viewer-message-bus.md)
with topic `hololab:timeline/scrub`. The wire format below remains supported
for older viewers and nested Pack wrappers.

The host registers mounted canvas iframe windows. Each load gets a new
session. Only same-origin messages from a registered window and with its
current session are accepted. Viewer IDs and graph node IDs are unnecessary
and may repeat. The scope is the rendered canvas, independent of its ID,
with each iframe window counted separately. Dock and inspector previews
outside that scope keep local behavior. The protocol runs inside HoloLab's
existing trusted same-origin pack boundary.

| Direction | Message | Fields beyond `type` and `version: 1` |
| --- | --- | --- |
| Viewer → host | `hololab-timeline-probe` | Optional startup retry |
| Host → viewer | `hololab-timeline-init` | `session` |
| Viewer → host | `hololab-timeline-ready`, `hololab-timeline-unready` | Echo `session` |
| Viewer → host | `hololab-timeline-scrub` | `session`, `progress` |
| Host → viewer | `hololab-timeline-seek` | Recipient's `session`, `progress` |

Use the exact origin for `postMessage`, and check both the parent window
and origin on receipt. Send `ready` when a seekable timeline is available.
Older hosts ignore the probe. Older frames ignore init and receive no seeks.
Cross-origin frames do not participate.

Progress is a finite number in the inclusive range 0–1. Convert from the
source's slider value at each trusted Meta mouse scrub, and convert back into
the recipient's own domain. A discrete timeline rounds to its nearest frame.
Apply a seek directly to the viewer's time, preserving its playback mode,
direction and camera settings. A playing viewer continues from the new
position according to its own cadence and existing focus rules. Never emit
scrub from an incoming seek, playback tick, keyboard seek, unmodified wheel seek, or ordinary
drag. The host does not retain or replay positions, does not send a seek back
to the source, and sends only to currently opted-in recipients.

The built-in FTGS PLY and SplaTV views share the Gaussian adapter. An
incoming seek invalidates the renderer even when the receiving card is
unfocused. The renderer draws the requested time and any completed sort
result, then returns to idle under the existing focus policy. COLMAP4D
uses its range control; Pi4 uses its frame slider and rebases its playback
clock when seeking. LaGSplat seeks using its existing simulation scrubber.
Pi4's captured-camera follow mode still tracks the
selected frame. The COLMAP4D image-sequence preview currently uses browser
native video controls. Its control internals do not expose a portable scrub
gesture API, so that preview remains local, as do static 3D and other
viewers without an opt-in adapter. A package that ships its own viewer can
adopt this protocol in a new immutable package version. Package versions
that use the built-in viewer by tag need only the matching host/viewer
frontend build.

A pack can wrap an embedded renderer. Its outer iframe is the registered
window. Relay init and seek only from the parent to the current inner
iframe, and relay ready, unready and scrub only from that inner iframe,
using the same session. On an inner model reload, revoke readiness before
replacing the frame. The SplaTV pack wrapper adds this relay in
`k4d/stg-to-splatv@0.1.2`.
