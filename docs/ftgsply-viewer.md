# Native FreeTimeGS PLY viewer

`ftgsply` is the data tag and preview viewer ID for native `.ftgs.ply`.
The global tag registry resolves any producer's `ftgsply` output to this
viewer. Explicit viewer selections remain authoritative, subject to the
existing type policy for historical text placeholders.
`freetimegs-model` continues to describe training/checkpoint state, not PLY.

The frontend uses `embed=ftgsply` and `ftgsply_scene`. It shares the existing
Gaussian iframe, camera/focus handling and time controls with SplaTV. Playback
preferences use `colmaputil.ftgsply.playback`; the SplaTV key remains unchanged.
The time range is normalized [0, 1]. The playback cycle is a UI preference,
not the recording's frame rate or duration.

The vendored ColmapUtil includes the native FTGS integration from the local
upstream checkout, HoloEngineRuntime `10d88b6` (FTGS implementation `b7f56e7`,
merged with the existing runtime fixes). The embed entry recognizes both
`splatv` and `ftgsply`; unknown/COLMAP embed modes keep the COLMAP application.
That runtime detects FTGS from PLY contents and loads it through
`usePlyLoader` into the existing 4D pipeline, using the upstream native parser,
4D/SH shaders and time-aware worker together. No per-pack renderer or file
conversion step is added. The URL pathname must retain `.ftgs.ply`.

Direct file outputs need only the `ftgsply` tag. A directory output must
specify its exact member, for example:

```yaml
outputs:
  ply:
    tags: [ftgsply]
    storage: dir
    preview:
      viewer: ftgsply
      member: model.ftgs.ply
```

FreeTimeGS to-viewer 0.1.1 uses that directory contract because its existing
exporter writes `model.ftgs.ply` inside the output directory. Version 0.1.0
incorrectly declared file storage. Keep the original source root/version;
manifest bytes are part of identity. Do not relabel historical handles or
saved snapshots. New versions require the normal install/run workflow after
these local changes are integrated; no registry publication is part of this
change.

Validation includes read-only ASGI tests with in-memory stores (no database
writes), preview dispatch tests, and the existing native FTGS/legacy runtime
tests. The preview dispatch tests stub iframe contents deliberately; they
verify routing, not graphics. Actual browser rendering needs WebGL2 and a
matching reference camera for visual acceptance.

`frontend/e2e/gaussian-runtime.spec.ts` exercises the actual built embed entry
without replacing iframe HTML. Set `GAUSSIAN_RUNTIME_ORIGIN` to an isolated
build server or gateway. Set `FTGS_RUNTIME_ASSET` and `SPLATV_RUNTIME_ASSET` to
existing same-origin artifact URLs to additionally check native first-sort
logs, submitted canvas frames, different canvas images at t=0/1, and playback.
Those artifact tests skip explicitly when no real asset URL is supplied.
