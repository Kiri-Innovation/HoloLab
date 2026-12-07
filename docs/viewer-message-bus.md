# Canvas Viewer message bus

A Viewer iframe mounted by the HoloLab canvas can subscribe to named events
and publish JSON values. The topic name and JSON shape are agreements between
Viewers. For example, one Viewer can publish a point selection and another can
highlight the corresponding point. No type tag or Pack manifest flag is needed.

The bus only delivers live events. Each canvas has its own scope, including
a separate scope when opening another workflow or snapshot. The inspector
and other surfaces outside the canvas do not participate. Multiple instances
of the same Viewer can subscribe. The source iframe never receives its own
event, even if it subscribes to the topic. The bus retains neither events nor
the current value of a topic, so a new subscriber waits for the next event.

## In a Viewer

```js
import { connectViewerBus } from '/colmaputil/viewerBus.js';

const bus = connectViewerBus();
const unsubscribe = bus.subscribe('example:point selected', point => {
  if (point && Number.isInteger(point.id)) highlight(point.id);
});

selectionButton.addEventListener('click', () => {
  bus.publish('example:point selected', { id: selectedPointId });
});

// On component teardown:
unsubscribe();
bus.disconnect();
```

Create one connection per document and share it across components.
Subscriptions can be set before the handshake. `bus.connected` reports whether
the parent has supplied a session. `publish` returns true once a valid message
is posted, without a delivery receipt. A standalone Viewer or an older host
without the bus leaves the connection inactive. On installations without the
SDK asset, a Pack can use optional dynamic import with a local fallback.

Each callback receives a fresh JSON value, including when several callbacks
subscribe in one iframe. Callbacks never automatically republish an event.
The SDK suppresses synchronous publish to the same topic from its callback.
Explicit publishes to other topics are allowed. Avoid creating reciprocal
event chains across topics. Use independent user inputs to produce shared
changes.

Use printable custom topic strings up to 160 UTF-8 bytes. Unicode and embedded
spaces are allowed. Empty strings, leading or trailing whitespace, control
characters and lone surrogates are rejected. Each iframe may subscribe to
64 topics. Choose a Pack or team prefix for topics intended for reuse.

A payload is one JSON value of at most 16 KiB in its serialized UTF-8 form and
at most 64 levels deep. Supported types are string, finite JavaScript number,
boolean, null, dense array and plain record. Integers requiring precision beyond
JavaScript's safe range should be encoded as strings. Undefined, non-finite
numbers, functions, BigInt, symbols, cycles, sparse arrays, accessors and class
instances are rejected. Object keys `__proto__`, `constructor` and `prototype`
are rejected at every depth. There are no transferables or shared references.
Publish throttling applies per iframe (256 tokens burst, 180 per second) and
per canvas for deliveries (2,048 tokens burst and per second). Larger
payloads and fan-out use more tokens. Excess events are dropped without
queuing or replay. Local Viewer controls do not wait for delivery.

## Nested Pack iframe

The immediate parent of the canvas iframe is the HoloLab host. If a Pack
embeds another same-origin Viewer inside its outer iframe, add a relay to
that outer iframe:

```js
import { relayViewerBus } from '/colmaputil/viewerBus.js';

const stopRelay = relayViewerBus(document.querySelector('#inner-viewer'));
// Call stopRelay() before replacing the iframe element or unmounting the Pack.
```

The relay verifies the parent and chosen child as separate windows, maps the
host session to a separate child session, and revokes forwarded subscriptions
when the child reloads. Each relay represents one bus participant. A cross-origin,
opaque-origin or unregistered frame cannot opt in. A Pack with a relay should
let that relay own its outer connection and keep legacy relays separate when
supporting legacy child renderers. The SDK is intended for HoloLab's trusted
same-origin Pack environment. Same-origin Pack scripts can already access
the parent document, so the bus does not provide a sandbox for hostile Packs.

## Wire protocol v1

Every envelope has `{ type: 'hololab-viewer-bus', version: 1, op }`.
Use the exact target origin for every send. The host verifies the origin,
registered iframe window and session before accepting operations. The
session changes on iframe load, invalidating subscriptions and stale
messages. Use the browser's message source, never a source ID supplied in
the payload. Unmount removes the instance and its subscriptions.

| Direction | Operation | Fields |
| --- | --- | --- |
| Viewer → host | `probe` | Optional handshake retry |
| Host → Viewer | `init` | `session` |
| Viewer → host | `subscribe`, `unsubscribe` | `session`, `topic` |
| Viewer → host | `publish` | `session`, `topic`, `json` |
| Host → Viewer | `event` | Recipient's `session`, `topic`, `json` |

`json` is a string containing the serialized JSON value. The host validates
it and the receiving SDK parses it independently for each subscriber.

## Timeline compatibility

`hololab:timeline/scrub` carries one finite number in [0, 1]. Built-in
Viewers use it for the existing ⌘ mouse scrub interaction. The host translates
v1 legacy timeline interactions into the same topic and picks one transport
per recipient. A modern Viewer uses the bus after its handshake and falls
back to the old timeline protocol on older hosts or wrappers. Legacy listeners
without the bus still receive legacy seeks. Both transports stay supported
while deployed Packs depend on them. Custom topics require a bus-aware Pack
wrapper when the Viewer is nested. See [the interaction and legacy wire
format](./viewer-timeline-sync.md).
