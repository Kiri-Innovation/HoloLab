# col4d/colmap4d-from-array@0.2.0

Restores unmodified exposure-group selections produced by
`col4d/colmap4d-to-array@0.2.0` into a canonical single-source `colmap4d`
model with a locked `colmap4d@0.2.0` output Type Pack.

Each input element must carry `.colmap4d-array.json`
(`format: hololab.colmap4d-array.element.v2`) matching its content SHA-256
digests and a single consistent source namespace. Edited elements, mixed
sources, missing provenance, legacy `0.1.x` arrays, and empty selections are
explicitly rejected instead of inventing reconciliation or remapping IDs.
Duplicate selections deduplicate identical entities by ID; equal timestamps do
not deduplicate distinct IDs. Original RGB/RGBA pixels (including alpha
channels), nanosecond timestamps, shared/unused cameras, and reciprocal tracks
are preserved losslessly.
