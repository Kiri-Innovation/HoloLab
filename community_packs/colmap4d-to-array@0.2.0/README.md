# col4d/colmap4d-to-array@0.2.0

Materializes exposure groups as a real one-dimensional
`arrayed<colmap4d>[frame]`, ordered by original int64 nanoseconds. Equal
exposure times form one group; positions are zero based, not IMAGE_IDs.

Initial domain: canonical BIN, strictly increasing unique point IDs, complete
ordered `points_t`, one source observation per point, exact reciprocal tracks,
complete image times and valid RGB/RGBA pixels. Multi-track and noncanonical
layouts fail explicitly. Source files are not changed. Each group contains a
complete model, original point/image IDs, observations, ns timestamps, metadata
and independently copied pixels (preserving alpha channels byte-for-byte).
Cameras are retained in full, including shared/unused camera records. No
source-directory symlinks are emitted.

Per-element `.colmap4d-array.json` carries source namespace (SHA-256 of source
file hashes), position, exposure ns, image IDs, provider version and file
hashes (`format: hololab.colmap4d-array.element.v2`). The root manifest records
the ordered partition (`format: hololab.colmap4d-array.v2`). Ordinary
`slice` / `get-index` / `interval-pick` operate on these physical directories
without understanding their internal format.

`col4d/colmap4d-from-array@0.2.0` restores unmodified selections produced by
`col4d/colmap4d-to-array@0.2.0`. It deliberately rejects edited elements,
missing provenance, or legacy `0.1.x` provenance instead of inventing
reconciliation or fabricating compatibility. Duplicate selections deduplicate
identical entities; equal timestamps do not deduplicate distinct IDs.
Clock/metadata/namespace or content conflicts fail; IDs are never remapped.
Empty selection restoration is an explicit error.

Validation: `python -m unittest discover -s <this directory> -p test_convert.py`.
Requires the declared `colmap4d>=1.0.6`, `numpy` and `pillow` environment.
