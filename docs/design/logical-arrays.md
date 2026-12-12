# Logical array operations

A typed scalar output can expose one positional axis. Its locked Type Pack
declares `array_access` and implements `ArrayValue` (index) or
`SliceableArrayValue` (index and slice). The type owns element order,
membership and serialization. `builtin/get-index@0.2.0` and
`builtin/slice@0.2.0` compile against the exact producer output lock and
execute in the producer's runtime environment. A slice retains the producer's
scalar type. An index returns the Type Pack's declared element type and storage.

Physical directory arrays keep their existing shape, builtin operations and
fan-out. Author an explicit producer for a physical array when the downstream
contract requires it. Device assignments for logical operations must provide
matching producer installations and Type Pack locks.

## COLMAP4D workflow changes

- For a complete model, bind a producer with the `colmap4d@0.2.0` output
  lock. Existing unpacked model outputs can pass through
  `col4d/colmap4d-array-access@0.1.0`. Connect to the 0.2.0 builtin. One
  position includes every camera observation at the exact nanosecond exposure
  timestamp. The canonical binary, reciprocal single-source track profile is
  required for selection.
- For one camera observation, use the `4d_cams` output from
  `col4d/colmap4d-split@0.3.0`, or bind an existing camera component using
  `col4d/colmap4d-cams-array-access@0.1.0`. Connect to
  `builtin/get-index@0.2.0`. Indices sort by timestamp, then image ID.
- For a physical camera array feeding a mapped job, use
  `col4d/colmap4d-sample-cameras@0.1.0`. Set `start` and `interval`
  to the same positional values as a prior interval selection.
- A historical graph that connected an implicitly converted model to an
  arbitrary array consumer requires redesign around an explicit physical
  array producer. Historical snapshots and artifact references remain readable.


## Explicit conversions

Use `col4d/colmap4d-to-array@0.2.0` to materialize a model as an
`array<colmap4d>[frame]`. Its elements preserve the source and exposure
identity (`.colmap4d-array.json`) needed by `col4d/colmap4d-from-array@0.2.0`.
Use `col4d/colmap4d-cams-to-array@0.2.0` for a physical camera array and
`col4d/colmap4d-cams-from-array@0.2.0` when the selected leaves need to be
reassembled into a timed camera component (`.colmap4d-cams-array.json`). Both
inverse nodes depend on the matching `0.2.0` explicit producer's provenance and
explicitly reject missing or historical `0.1.x` provenance rather than
fabricating compatibility; historical `0.1.x` arrays remain consumable with the
immutable `0.1.1` inverse packs or can be regenerated with `0.2.0`. Camera JSON
written by logical index or sampling carries its camera data and time, but
lacks that inverse provenance.

These are ordinary nodes with explicit input and output ports. A raw model or
camera component can also use a 0.2.0 builtin directly when its producer offers
the locked logical type described above.
