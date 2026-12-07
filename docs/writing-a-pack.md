---
title: 编写 Pack
group: 接入算法
order: 10
---
# Writing a HoloLab pack

Keep each algorithm pack in a stable source directory in its algorithm repository.

```text
my-algorithm/
└── packs/
    └── my-algo/
        ├── manifest.yaml
        └── adapter.py
```

Use `packs/<name>/` with the unscoped name as the directory basename. Put the
package name (for example `community/my-algo`) and version in `manifest.yaml`.
Edit the pack in place for each release. Publish any version you need to keep
to the community registry before moving the source forward. A published release
is immutable, including its manifest. To reproduce a release, install the exact
`scope/name@MAJOR.MINOR.PATCH` and use the recorded code hash when available.
See [community publication](/docs/contributor/introduction).

Create the stable directory and use the example below as a starting point.
`hololab pack init NAME@VERSION` still scaffolds a versioned path (and may
include a scope subdirectory). If using it, move the generated directory to
`packs/<name>/` before configuring the source. Run
`hololab pack validate packs/my-algo` from the algorithm repository.

## What the node scans

The **Pack sources** setting (`pack_dirs`) accepts absolute paths for both
algorithm packs and type definitions.

- An exact `.yaml` or `.yml` file selects that manifest.
- A directory with `manifest.yaml` selects that manifest. An installation
  receipt selects the installed algorithm manifest at its recorded location.
- Otherwise discovery checks for `manifest.yaml` down to three directory
  levels below the source (the source itself is level zero). When the
  source has a top-level `packs/` directory, algorithm discovery stays
  in that container and type discovery also checks its siblings.
- Directory symlinks, hidden directories, work outputs, caches, test
  fixtures, and package interiors are skipped. Nested Git checkouts keep
  the legacy shallow lookup. Configure the checkout itself to scan it fully.

Each manifest holds one YAML document. `kind: Algorithm` uses the algorithm
schema. `kind: Type`, legacy `kind: TypeSet`, and a type definition with
no `kind` use the type loader. Earlier sources win for duplicate type
names, with HoloLab's built-in definitions as fallback. Installed archives
only supply their receipt-selected algorithm manifest.

The node refreshes discovery on Pack Sources changes and pack reload events.
The gateway refreshes its type catalogue from its local node configuration on
start and on pack updates. For gateway previews and summaries, the source
must be accessible and configured on the gateway host. Type hooks and
preview assets come from these trusted local sources.

For Colmap4D, use the Colmap4D checkout's `integrations/hololab` directory
as the source root. It contains `types/<name>/manifest.yaml` and Split
0.2.0 at `algorithms/colmap4d-split/manifest.yaml`.

The effective install directory is scanned before the old default install
directory (when it contains receipts), then configured `pack_dirs` in order.
The first copy of the same manifest name and version wins. Different versions
can coexist. A legacy unscoped name and its `kiri/` alias at the same version
can make dispatch ambiguous. The `builtin/` namespace is reserved for
HoloLab's shipped packs.

`pack_dirs` controls local source discovery and `installed_packs` controls the
installation directory. The connected node reports its discovered offerings in
its inventory. The gateway's `/api/pack-catalog` combines those offerings by
package identity and can enrich them with central metadata. `pack_sources`
configures community registry roots for browsing and installation. A registry
listing alone does not make that version runnable on a node.

## Minimal `manifest.yaml`

```yaml
apiVersion: hololab.dev/v1
kind: Algorithm
name: community/hello-world
version: 0.1.0

description: "Prints greetings and writes a file."
category: "demo"
docs: |
  A minimal demo pack. Reads no input; writes a greeting into
  ``out_dir/hello.txt`` under the workspace root.

# What this node reads. Ports are typed by their ``tags`` — the object
# type. Wiring also checks collection structure and applicable axis labels.
# Storage controls transport. Omit ``inputs`` entirely for source packs.
inputs:
  seed:
    tags: [text]
    required: false
    description: "Optional greeting seed."

# Scalar knobs shown in the inspector. Distinct from ports; never tagged.
params:
  greeting:
    type: string
    default: "hello"
    description: "Word to print in the output file."

# What this node produces. At least one output is required.
outputs:
  out_dir:
    tags: [text]
    description: "Directory containing hello.txt."

# Runtime plumbing. ``env`` is a logical env name; the node maps it to
# a real conda prefix via ``node config.yaml → envs.<name>``.
runtime:
  env: kiri
  gpu:
    required: false
  expected_duration_min: [0.01, 0.5]
  resources:
    scratch_gb: 0.1
    mem_gb: 0.5

# The command template. ``{{ inputs.<port> }}``, ``{{ outputs.<port> }}``,
# ``{{ params.<name> }}``, and ``{{ scratch_dir }}`` are substituted by
# the node before the subprocess spawns.
exec:
  shell: |
    set -euo pipefail
    OUT="{{ outputs.out_dir }}"
    mkdir -p "$OUT"
    echo "[ITER 1/1] writing hello"
    echo "{{ params.greeting }} from hololab" > "$OUT/hello.txt"

# Optional marker. The node writes it after successful execution and
# can reuse the outputs of an existing job workspace.
idempotency:
  marker: "{{ outputs.out_dir }}/.hololab-done"

# Regex the node scans stdout for; captures (current, total). Keeps the
# ``ITER 1/N`` progress rings in the UI in sync.
progress:
  stdout_regex: '\[ITER (\d+)/(\d+)\]'

# Optional inline previews for the canvas node's preview drawer.
previews:
  - id: hello
    type: text
    path: "{{ outputs.out_dir }}/hello.txt"
```

Full field reference: [`pack-spec.md`](pack-spec.md).

### Making the ⌘/Ctrl+click "Jump to source" button useful

The canvas node header has a `</>` button. A plain click always opens
`manifest.yaml`. A ⌘/Ctrl+click opens the pack's core **implementation
script** when one is declared, or the manifest's directory otherwise.

To make ⌘/Ctrl+click jump straight to your main script, add `source_entry`
to the manifest — **relative paths resolve against the manifest.yaml's
own directory**:

```yaml
source_entry: main.py                    # sibling of manifest.yaml (recommended)
source_entry: subdir/main.py             # nested relative
source_entry: /opt/my-tools/main.py      # absolute
```

If your implementation is beside the manifest, `source_entry:
main.py` is enough — no path juggling.

User-created packs that keep everything inside the pack directory can
skip `source_entry` — ⌘/Ctrl+click then opens the directory itself so
the operator sees all the files at once.

## Registering a pack source

Use the panel or configure `pack_dirs` on the executing node.

### From the UI (recommended)

1. Right-side **Compute nodes** panel → click the ⚙ on your node.
2. Under **Pack sources**, click **+ Add path**, paste an absolute path
   (a directory or a specific `.yaml` file), click **Apply**.
3. The node rescans immediately and pushes a `packs_updated` frame to
   the gateway; the palette refreshes without a restart.

### From `config.yaml`

Edit `~/.hololab/node/config.yaml`:

```yaml
pack_dirs:
  - /home/dev/my-algorithm                          # repository containing packs/
  - /home/dev/other-algorithm/packs/convert          # one pack directory
  - /home/dev/my-tools/analyse.manifest.yml           # precise file
```

For a running node, use the UI to apply source changes. A node also reads
this file at startup. The legacy `packs_dir:` scalar goes first in the
merged list at load time.

## What can go wrong

- **Incompatible inputs.** Drag feedback reports a mismatched type,
  collection layer or axis label. Check the effective output and input
  contracts. A matching tag alone does not guarantee that their structures
  are compatible; the explicit `any` generic follows its own rule.
- **Path is not absolute.** `pack_dirs` entries must be absolute paths.
  `~/my-packs` in `config.yaml` gets expanded on load, but the API
  patch and CLI both reject relative paths outright.
- **`env: kiri` on a node that has no `envs.kiri`.** The node maps
  logical env names to conda prefixes in `config.yaml → envs`. Missing
  entry = the job fails at assignment with a clear message.
- **`resources` too optimistic.** The node preflights `scratch_gb`,
  `mem_gb`, and `gpu_mem_gb` against live disk/memory before it acks.
  Set these to the observed peak, not the average — a truthful estimate
  turns a mid-run SIGKILL into a fail-fast at assign time.
- **Manifest fails to load.** A YAML syntax error, a missing required
  field, or an unknown `apiVersion` gets logged as `pack manifest load
  failed` and the pack is dropped. Directory / file names never affect
  identity — `name` and `version` come from the manifest content, so
  renaming the directory won't help; open the log line and fix the
  manifest.
- **Two sources declaring the same pack.** The node keeps the first
  and warns about the second (`pack ignored — duplicate of an earlier
  source`). Reorder duplicate development roots within `pack_dirs`; an
  installed copy still takes precedence.

## Migrating an existing algorithm into HoloLab

### 1. Where the manifest lives

Commit `packs/<name>/manifest.yaml` and its adapter in the same algorithm
repository as the implementation. Keep official algorithm behavior intact.
Adapt inputs, invocation and outputs at the boundary. The HoloLab repository's
`community_packs/` retains published examples and is not a default source.

### 2. How to slice one algorithm into packs

**One algorithm = one pack** is the default. A pack has one
execution entry and produces one snapshot of outputs. If your
algorithm has clearly separable phases (SfM → training → export),
prefer one pack per phase and let users wire them on the canvas.

Signals that argue for splitting:

- One phase is CPU-only and quick; the next needs a 24 GiB GPU for
  hours. Splitting lets users retry the expensive step without redoing
  the cheap one.
- Users would reasonably want to pause between phases (inspect an
  intermediate output, adjust a param, resume).
- The intermediate artefact is a useful object on its own (e.g. a
  COLMAP directory that other tools consume).

Signals that argue for keeping it as one pack:

- The phases share a large in-memory state that would be expensive to
  serialize and reload.
- The intermediate isn't consumable by anything else and users would
  never inspect it.

### 3. Design your tags

Tags name the object type on a port. Leaf tags, collection structure and applicable axis-label rules together determine compatibility; explicit `any` provides generic matching. See [Pack ports](pack-spec.md#ports--tags-are-the-object-type).

- **Reuse an existing tag** when your output is genuinely the same
  object as an existing pipeline stage — `colmap`, `stg_model`,
  `splatv`, `video-source`. Look at `community_packs/` and the vendored
  official-pack manifests for the tag vocabulary in use.
- **Add a specialising tag** to an existing tag when yours is a
  subtype — e.g. `tags: [colmap, sharp4dgs_export]` means "a COLMAP
  directory that is also a sharp4dgs export." Downstream packs that
  read plain `[colmap]` still accept it; specialised consumers that
  need `[sharp4dgs_export]` can require it.
- **Invent a new tag** only when your object is genuinely new. Once
  chosen, it becomes a shared vocabulary token — future packs that
  consume it must use the same string.

If you want tag-driven default previews (splatv renderer, video grid),
add an entry to `hololab/gateway/tag_viewers.py::TAG_VIEWER_REGISTRY`;
every pack whose output carries that tag then gets the viewer for free.

### 4. Runtime coordination with the compute node

Two things need to line up with the node config on the machine that
will run the pack:

- **`runtime.env`** is a *logical* name. The node's `config.yaml` maps
  `envs.<name>` to a real conda prefix (e.g. `envs.kiri:
  /path/to/conda/envs/kiri`). Coordinate with the operator so the env
  they've provisioned matches the name in your manifest.
- **`runtime.resources`** — `scratch_gb`, `mem_gb`, `gpu_mem_gb`. The
  node runs a live preflight against `df` / `MemAvailable` before it
  acks a job; declaring a truthful *peak* turns a mid-run SIGKILL into
  a fail-fast at assign time. Measure once with a smoke run rather
  than guessing.

### 5. Wiring inputs, outputs, and scratch

- `{{ inputs.<port> }}` and `{{ outputs.<port> }}` render to absolute
  paths the node created for you. Write into `{{ outputs.<port> }}`;
  never write into `{{ inputs.<port> }}`.
- For temporary files that must NOT be part of the output, use
  `{{ scratch_dir }}`. Successful jobs schedule scratch and staging cleanup in
  the background. Failed-job data and failed cleanup attempts are left for the
  retention sweeper; do not assume immediate removal after every terminal state.
- For the optional `idempotency.marker`, use a path inside a directory
  output. The node writes it on success. If it already exists in the job
  workspace, the node verifies identity and validates existing outputs before
  reuse.

### 6. Choose an execution mode

Existing `exec.shell` templates and bundled host packs using `exec.python`
remain supported. Choose one execution entry. A community conda pack can
call its Python script from `exec.shell`. The runtime prepares paths and
collects the declared outputs for these modes.

Use typed execution only on a framework build that supports Typed worker API 1
on the target conda node. Check the target build before adopting it. The declarations below describe the prototype interface. See the
[pack execution reference](pack-spec.md#exec) for the existing modes.

```yaml
exec:
  typed:
    api: 1
    entry: adapter.py:track
```

Set `exec.typed.entry` explicitly as `file.py:function` and keep the entry
file beside `manifest.yaml`. Define keyword-only arguments for input ports
plus `params` and `ctx`. The worker decodes declared
ports through HType codecs and serializes returned HType values to output
artifacts. The supported types are `Image`, one-dimensional `Array[Image]`,
`VideoSource` and `Colmap4D`, with the corresponding port tags and storage
declared in the manifest. Return a value for a single output or a mapping
with exactly the declared output keys.

Treat a decoded `Array` as an ordered sequence. Preserve its positions when
staging files or relating inputs and outputs. Avoid a second filename sort or
implicit pairing of separate sequences. When an algorithm accepts alternative
input forms, branch explicitly on the provided values and validate any
required correspondence. Build the library's native file layout in the
framework-created `ctx.scratch`, then wrap the native result for serialization.
Keep borrowed files available until serialization finishes. The adapter owns
translation and routing. Keep the upstream algorithm and its behavior intact.

### 7. Verify the pack at three levels

1. **Developer checkout.** Run `hololab pack validate packs/my-algo`, then smoke
   test the adapter with representative small inputs. Capture dependency
   versions and expected outputs.
2. **Installable archive.** Use a temporary `file://` registry and installation
   directory. Install by exact version, prepare a clean environment, and verify
   dependencies and native imports from the installed copy. Review the archive
   contents and upstream license. The repository guide `docs/pack-registry.md` has a
   local registry exercise. See [environment setup](/docs/contributor/pack-environments).
3. **Target node execution.** Configure the source or install the release on
   the intended node. Verify the offered version and run a small workflow that
   exercises real inputs, the algorithm and declared outputs. Record which node
   and environment ran it. Schema validation and verified installation cover
   earlier stages of the check.

```bash
HOLO=http://127.0.0.1:8828
curl -fsS --get "$HOLO/api/pack-catalog" \
  --data-urlencode 'key=community/hello-world@0.1.0' | jq .
# Set JOB_ID to the smoke run's job ID.
curl -fsS "$HOLO/api/jobs/$JOB_ID/log?tail=200&stream=both" | jq -r '.lines[].line'
```

Use `manifest_path` and `source_dir` to trace an offering. If it is missing,
check the node log for manifest load errors and duplicate-source warnings.
The catalog confirms discovery. Use the smoke job and its artifacts for
execution evidence.

HoloLab-owned generic utilities live under `hololab/builtin_packs/` and ship
with the application. Follow the existing layout there. Algorithm-specific
packs live with their algorithms.

## Recommended node defaults

A pack can recommend `parallelism: 4` at the top level of `manifest.yaml`.
It must be at least 1; omitted or `null` leaves the framework default of 1.
The canvas copies it into the node at creation. It is not a runtime constraint
and does not enable `arrayed_toggle`. Existing nodes retain their own settings.
API clients must copy the catalog recommendation themselves.

Canvas `batch_size` is no longer supported. Old declarations are parsed only
for compatibility and ignored; algorithm-owned `params.batch_size` is unaffected.
Do not edit old manifests merely to remove the deprecated field: their code
identity must remain reproducible. Changing `parallelism` recommendations still
requires a new version; see [the pack contract](pack-spec.md#arrayed-and-arrayable).

## Writing an arrayable pack

An **arrayable** pack tells the framework "my exec is data-parallel over
its arrayed inputs — dispatch one shard per element." When the operator
turns on the "并行处理数组输入" checkbox on a node instance of your pack,
the scheduler mints one parent coordinator job plus N shard jobs. Each
shard runs your exec against one element of the arrayed inputs; the
framework aggregates their outputs into an arrayed output handle
automatically.

Three things you must do:

1. **Declare `arrayable: true`** at the top level of your manifest. That
   surfaces the checkbox in the Inspector.
2. **Keep your exec strictly per-shard**. No shared state across shards,
   no coordination, no appending to shared files. The framework routes
   each shard's outputs into a distinct per-element path; two
   shards writing to the same path is a bug your pack owns.
3. **Declare exactly what one call consumes and produces**. A single image
   requires `tags: [image], storage: file`; an image collection requires
   `tags: [image], arrayed: true, storage: dir, dim_labels: [cam]` (or its actual
   outer-first axis labels). Fan-out adds one outer layer; it does not replace
   an existing array. Use `scalar: true` inputs to broadcast a declared value.

System responsibility: reject deliveries that violate declared shape and decode
all image leaves before execution / publication. Developer responsibility:
ensure declarations match algorithm expectations. The system does not inspect
algorithm intent. `image_sequence` / `frame_sequence` type tags are rejected;
port names are independent and may retain those names.

Available template bindings inside the shell for shard jobs:

```
{{ shard.element_id }}    — the element key this shard is processing
{{ shard.index }}         — 0-based ordinal (sorted element order)
```

Both are exposed only for shard runs; StrictUndefined turns a stray
reference on a non-shard run into a template error rather than a silent
mislabelling — safe to sprinkle only where they're actually needed.

Output layout your shell writes to (same `{{ outputs.<port> }}` template
you already use — the framework routes it):

```
{{ outputs.<port> }}      — resolves to
                            {parent_workspace}/<port>/{shard.element_id}/
```

For `storage: dir`, write under `{{ outputs.frames }}/...`; the runtime
pre-creates that directory. For `storage: file`, write the file at the exact
output path; only its parent directory is pre-created. The parent handle
points at `{parent_workspace}/<port>/`, containing one file or bundle per shard.

Failure model (parent success requires every shard):

- Any shard failure marks the parent FAILED with a fail_message naming
  the failing element. The bounded worker pool drains scheduled shards;
  downstream nodes do not consume a partially successful parent.
- Retries and partial-success recovery are follow-ups; if you need
  per-shard retry today, do it inside your shell.

Example manifest for a pack that supplies its own `extract_frames.py`:

```yaml
apiVersion: hololab.dev/v1
kind: Algorithm
name: community/frame-extraction-example
version: 0.1.0
arrayable: true

inputs:
  video_dir:
    tags: [video-source]              # arrayed=false in manifest
                                      # → flips to arrayed at toggle time
outputs:
  frame_sequence:
    tags: [image]
    arrayed: true                    # one call produces a frame collection
    storage: dir
    dim_labels: [frame]              # fan-out adds an outer axis
runtime:
  env: kiri
exec:
  shell: |
    python "{{ manifest_dir }}/extract_frames.py" \
      --input-dir "{{ inputs.video_dir }}" --output "{{ outputs.frame_sequence }}"
```

When the operator turns off the checkbox, the same pack works as a
plain per-video extractor — no branching required.

## Where to look

- Schema — `hololab/manifest/schema.py::Manifest`
- Scanner — `hololab/node/packs.py::scan_packs`, `scan_multi_packs`
- Node config — `hololab/node/config.py::NodeConfig`
- Full pack spec — [`pack-spec.md`](pack-spec.md)
- Arrayed<T> type system — [`pack-spec.md`](pack-spec.md#arrayed-and-arrayable)
- Source and artifact location jumps require the Flops Cobrowser integration and configured device mapping.

## Keep node resources out of workflow parameters

Keep checkpoints, framework checkout locations and caches node-local. For
managed model files, use a versioned weights spec and
`hololab weights fetch --spec weights.json --only model` during setup, then
`hololab weights resolve --spec weights.json --only model` for offline lookup.
Use the pack's actual item ID. Setup hooks and jobs share the configured
`HOLOLAB_WEIGHTS_HOME`, `TORCH_HOME`, `HF_HOME` and `HF_HUB_CACHE`. The repository reference `hololab/weights/README.md` covers spec fields
and cache precedence. Keep checkpoint and checkout paths out of workflow
parameters.

Dataset locations such as `video_dir` remain user-controlled path parameters.
Required paths still need values and executing-node validation. An unset optional
path is omitted from editable and prepared params, including after clearing the
editor; it is not a `null` placeholder. Legacy templates can read an absent
optional path as `None` at render time without persisting that binding.
