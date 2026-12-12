# col4d camera component array converters 0.2.0

`col4d/colmap4d-cams-to-array@0.2.0`: scalar `4d_cams` (`colmap4d-cams`,
directory) → `cameras` (`arrayed<colmap4d-single-cam>[camera]`, physical array
directory of JSON files).
`col4d/colmap4d-cams-from-array@0.2.0` provides the inverse ports with a locked
`colmap4d-cams@0.2.0` output Type Pack.

Each `IMAGE_ID` produces one leaf, joining `CAMERA_ID` for intrinsics. Shared
intrinsics do not collapse poses. Leaves are sorted by signed integer timestamp
then `IMAGE_ID`; zero-padded filenames preserve this order under `interval-pick`
and `slice`.

## Unified single-camera contract

A `colmap4d-single-cam` JSON has exactly seven fields: `model`, `width`,
`height`, `params`, `qvec`, `tvec`, `timestamp_ns`. `timestamp_ns` is a signed
int64 integer in nanoseconds, never a float, string or boolean. Poses remain
world-to-camera, quaternion `wxyz`. Time is inside the leaf and available to
consumers without reading sidecars.

`colmap-single-cam` contains the six geometry fields without time. Use
`col4d/single-cam-drop-time@0.1.0` for explicit lossy conversion to that type.

## Lossless identity and time restoration

`.colmap4d-cams-array.json` (`format: hololab.colmap4d-cams-array.v1`) records
original IDs, table order, leaf hashes, intrinsics, `time_meta` bytes, and a
redundant original timestamp snapshot. `.colmap4d-cams-array/images.bin` retains
image records, including names and observations, streamed in 1 MiB chunks.

`from_array` validates each leaf's seven-field contract and signed int64
timestamp, then writes `times.bin` using **the leaf's `timestamp_ns`** and
original ID/order. Full-leaf hashes require unmodified source leaves. Duplicate
selections deduplicate by original `IMAGE_ID`; mixed sources, tampered leaves,
legacy `0.1.x` provenance, and empty selections fail explicitly. All three
binary files and `time_meta.json` are byte-identical on a full roundtrip.

`interval-pick` selects indexes, not time intervals. It preserves seven-field
leaf bytes through symlinks, including `timestamp_ns`, and links retain access
to hidden provenance beside the source leaves.

## Supported inputs and portability

Input: root `cameras.bin`, `images.bin`, `times.bin`, `time_meta.json`,
nonempty images, unique IDs, complete time coverage and explicit `ns`
`clock_domain`. Text COLMAP tables and empty selections are unsupported.

To move an array, copy `.colmap4d-cams-array.json` and `.colmap4d-cams-array/`
with the leaves. Historical `0.1.x` camera arrays require `0.1.1` for inverse
restoration or regeneration with `col4d/colmap4d-cams-to-array@0.2.0`.
