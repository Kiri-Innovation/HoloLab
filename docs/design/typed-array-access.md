# Logical arrays in Type Packs

A scalar artifact can expose a logical outer axis through its locked Type Pack.
Its ordinary port type, stored representation and existing scalar consumers
stay valid. Physical `arrayed<T>` artifacts still enumerate positional
directory entries. Workflows that need to materialize or reassemble a
physical array can connect explicit conversion nodes.

## Codec contract

An `ArrayValue[T]` implements `__len__()`, `at(position)` and
`element_type()` in addition to its normal `HType` codec. The element is
another codec from the same Type Pack or a pinned direct dependency.
`array_access` in the Type manifest declares the axis, exact element Type
reference, element storage, and whether slicing is supported. Discovery reads
that declaration from the installation lock without importing Python code.
The worker checks the declaration against the codec before it reads the input.

Positions are zero-based offsets in a deterministic codec-defined order.
Negative indices and out-of-range positions fail. An empty value has length
zero and has no valid index. `SliceableArrayValue` additionally implements
`select(positions)` for an increasing range with a positive step. A slice
uses an inclusive start, exclusive end, and `-1` as the end-of-array sentinel.
The framework checks the result type and cardinality. An empty selection is
valid if the codec can represent it. The worker validates and writes only the
selected result. Recomposition from an arbitrary collection is outside this
interface. A future aggregation capability would need its own provenance,
duplicate, ordering and conflict rules.

The worker matches the release, manifest and codec digests in the frozen
binding against the executing node's installation before importing the codec.
An artifact provides bytes only. A directory result contains its own regular
files and cannot depend on a link to input or scratch storage. Output
publication is an atomic rename within the destination filesystem.

## Path-based producers

An algorithm can declare `output_type_packs` for fixed scalar output ports
whose stored artifacts a Type Pack can read. Use this for a shell command or
typed entry that already writes the expected representation. The declaration
does not bind the producer's arguments or serialize its result again.
Installation resolves the referenced types and their dependencies into the
same lock used by logical operations. Each worker imports the codecs it uses
and their declared dependencies. A port can use either this declaration
or `exec.typed.type_packs`. An output with inherited tags or a physical outer
array cannot use `output_type_packs`.

Check codec imports in the producer's runtime environment and verify the
output profile on real samples. Consumer nodes using a different compute
node need the matching producer release, environment and Type Pack lock.
Older nodes can still run the ordinary producer command. Upgrade the node
and reinstall the release to enable the output lock.

## Graph integration

The node inventory advertises capabilities per exact installation. The
compiler must bind them on the particular producer edge and record the
resolved operation, source port, Type Lock and output storage in frozen
execution. A matching tag alone does not prove array access. A consuming
builtin should keep its existing physical-array path and use the class worker
only when there is a verified logical binding. An index yields the declared
element type, a slice yields the same container type, and length yields an
integer. A node using an older builtin version should keep its recorded
execution behavior.

Execution should prefer the producer's compute node when that avoids
transferring the complete input. Execution on another node requires the same
locked codecs and a matching environment. The normal handle and job lineage
must record the original handle as a dependency. Generic fan-out currently
enumerates physical array entries. A future native logical fan-out must
resolve positions through the codec and create valid persisted shard inputs
with their own lineage. A scalar object must never be handed to the physical
enumerator solely because it advertises logical access.

## Rig capture

The logical member is a physical camera's complete recording within the
session. The codec defines a stable natural alias order and retains alias
and device identity independently of position. Each item preserves its
video, timing and integrity sidecars, and original session metadata. Keeping
the original session window origin lets versioned downstream extraction
produce the same absolute window from a subset. The existing extraction
version derives its origin from its input camera set. The existing
joint-reconstruction pack also requires the full rig for its fixed preset.

The bundled `get-index`, `slice`, and `array-length` 0.2.0 declarations opt
in to logical dispatch. The 0.1.0 implementations remain available for
existing graphs. The `rig_capture` codec rejects empty subsets because
the capture format and its current consumers require a camera. A slice
keeps the original session's metadata and records the selection in
`rig_map.json`.
