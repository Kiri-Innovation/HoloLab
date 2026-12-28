// Types shared with the Python backend. Kept as plain interfaces so we don't
// need a code generator in day 0. If the surface grows, we can generate these
// from the pydantic models.

export interface Envelope<T = unknown> {
  v: number;
  id: string;
  kind: string;
  payload: T;
  ts: number;
}

// Node-maintained, time-stamped display evidence.  Execution still performs
// its separate fresh authority check.
export interface EnvironmentReport {
  status: "undeclared" | "satisfied" | "missing" | "unknown";
  // Absolute conda prefix resolved by the reporting node for runtime.env.
  // Absent for host runtimes, unavailable mappings, and older nodes.
  prefix?: string;
  checked_at?: number | null;
  issues: {item: string; required: unknown; actual: unknown; remedy: string}[];
  requires?: Record<string, unknown> | null;
  runtime?: {mode?: "conda" | "host"; env?: string | null} | null;
  environment_fingerprint?: string;
  hardware?: Record<string, unknown>;
  stale?: boolean;
  next_recheck_at?: number;
}

export interface PackInventoryEntry {
  name: string;
  version: string;
  manifest_hash: string;
  code_sha256?: string | null;
  content?: {
    files: number; bytes: number; root_abs: string;
    hot?: {files: number; bytes: number} | null;
    cold?: {files: number; bytes: number; directories?: string[]} | null;
    excluded?: {files: number; bytes: number; top_level?: ContentTopLevel[]} | null;
    top_level?: ContentTopLevel[] | null;
    tree?: ContentTreeNode[] | null;
  } | null;
  // Absolute path of the manifest.yaml on the producing node.
  manifest_path?: string | null;
  // Which entry from the producing node's pack_dirs this pack was
  // loaded from — may be a file (precise-file mode) or a directory.
  // Null on rolling upgrades where the node hasn't reconnected yet.
  source_dir?: string | null;
  runtime?: {mode?: "conda" | "host"; env?: string | null} | null;
  environment?: EnvironmentReport | null;
}

export interface ContentTopLevel {
  name: string;
  layer: 'hot' | 'cold' | string;
  files: number;
  bytes: number;
}

export interface ContentTreeNode extends ContentTopLevel {
  kind: 'file' | 'directory' | string;
  children?: ContentTreeNode[];
  children_truncated?: number;
}

export interface GpuInfo {
  count: number;
  total_vram_gb?: number;
  name?: string;
  driver_version?: string;
  cuda_version?: string;
}

export interface NodeOnlinePayload {
  node_id: string;
  node_name: string;
  packs: PackInventoryEntry[];
}
export interface NodeOfflinePayload {
  node_id: string;
  reason: string;
}
// ``workflow_updated`` — pushed by the gateway on every successful
// ``POST /api/workflows``. Every open tab of the affected workflow
// uses it to sync without polling; the initiating tab compares
// ``origin`` against its own per-tab id and ignores the round-trip
// of its own edit.
export interface WorkflowUpdatedPayload {
  workflow_id: string;
  name: string;
  updated_ts: number;
  origin: string | null;
}
export interface WorkflowChangedPayload {
  id: string;
  rev: number;
  name: string;
  graph: WorkflowGraph;
  request_id?: string | null;
  path?: string | null;
  missing: boolean;
  rejected: boolean;
  saved: boolean;
  error?: string | null;
}
export interface JobUpdatePayload {
  case_id?: string | null;
  job_id: string;
  state: string;
  workflow_id: string;
  algorithm_name: string;
  algorithm_version: string;
  // Populated for workflow-driven jobs; null for ad-hoc /api/jobs/run triggers.
  // The frontend uses this to key runtime state by canvas node id.
  graph_node_id: string | null;
  // The snapshot this job belongs to. Present for every workflow-driven
  // job (fan-out parent + shards + regular). Null only for ad-hoc jobs.
  // The canvas ``job_update`` handler filters upserts into
  // ``latestSnapshotJobs`` by this — the identifier is what lets a
  // background-created shard's first ``pending`` frame arrive at the
  // frontend and know it belongs to the current snapshot.
  snapshot_id?: string | null;
  // Only populated on the terminal transition to done — maps
  // output_port_name -> handle_id. Feeds the in-canvas preview drawer.
  output_handles?: Record<string, string> | null;
  progress?: { current: number; total: number } | null;
  fail?: { reason: string; exit_code?: number; message?: string } | null;
  started_ts?: number | null;
  // Fan-out shard bookkeeping — set on shard jobs so the Recent Jobs panel
  // can collapse each parent + its shards into a single group row.
  parent_job_id?: string | null;
  shard_element_id?: string | null;
  // Set on the fan-out *parent* row — the planned shard count fixed at
  // fan-out start, before the first shard exists. Frontend uses it as the
  // progress denominator so the display doesn't drift up as new shard
  // rows arrive (lazy creation would otherwise inflate the total).
  expected_shards?: number | null;
  // Set on batched shards (batch_size > 1) — the full element list the
  // shard covers. Frontend sums lengths across done shards to render
  // element-level progress alongside the shard fraction (a shard=8 batch
  // completes 8 elements at once, so the operator wants to see element
  // throughput, not just the coalesced-shard count). NULL when
  // batch_size=1: the scalar ``shard_element_id`` is the only bookkeeping.
  shard_element_ids?: string[] | null;
}

// GET /api/jobs — same shape as JobUpdatePayload plus workflow bookkeeping.
export interface JobSummary {
  job_id: string;
  workflow_id: string;
  snapshot_id?: string | null;
  case_id?: string | null;
  node_id: string | null;
  graph_node_id: string | null;
  algorithm_name: string;
  algorithm_version: string;
  state: string;
  progress: { current: number; total: number } | null;
  fail_reason: string | null;
  created_ts: number;
  updated_ts: number;
  started_ts?: number | null;
  parent_job_id?: string | null;
  shard_element_id?: string | null;
  expected_shards?: number | null;
  shard_element_ids?: string[] | null;
}
export interface LogChunkPayload {
  job_id: string;
  lines: string[];
  stream: string;
}

// ---------------------------------------------------------------------------
// Pack catalog (GET /api/pack-catalog)
// ---------------------------------------------------------------------------
//
// Ports are typed by their tag set (the "object type"). Storage form is an
// internal transport hint (dir vs single file) and never affects edge
// compatibility — it exists on the wire only to help downstream nodes
// materialize the payload correctly.

export interface PortSpec {
  tags: string[];
  storage: "dir" | "file";
  description: string | null;
  // Cardinality flag — true means the port carries an ``arrayed<T>`` (a
  // directory whose immediate subdirs are elements). Non-arrayable packs
  // declare this at manifest time; arrayable packs get it flipped per
  // graph node by ``GraphNode.arrayed_toggle``. See docs/pack-spec.md.
  arrayed?: boolean;
  // Per-dimension semantic labels for arrayed ports. Outer dim first.
  // ``["frame","camera"]`` = 2-D arrayed<arrayed<T>> where the outer
  // element is a frame and the inner element is a camera. Length must
  // equal the actual arrayed depth (``arrayed=true`` + ``dim_labels=["frame"]``
  // = 1-D). Optional so pre-migration manifests keep working — chip
  // shows ``[N]`` per depth level, empty label = size only, no label.
  // See docs/pack-spec.md#dim-labels.
  dim_labels?: string[];
  // When true, the port is always non-arrayed regardless of the node's
  // arrayed_toggle. On outputs: each invocation produces one item (the
  // framework aggregates shards). On inputs: the port receives the full
  // broadcast handle, not a per-element shard subdir.
  scalar?: boolean;
}

export interface PortTypeVariant {
  tags: string[];
  arrayed?: boolean;
  dim_labels?: string[];
  storage?: "dir" | "file";
}

export interface OutputPreviewSpec {
  viewer: string;
  options?: Record<string, unknown>;
  entry?: string | null;
  // For single-file viewers this is a literal relative path inside a
  // dir-storage handle. For ``video-grid`` it is an optional glob (e.g.
  // ``*.mp4``) that filters the directory listing; omitted → any common
  // video extension.
  member: string | null;
}

// GET /api/handles/{id}/summary — server-parsed metadata. See
// hololab/gateway/handle_summary.py for the fields per ``kind``.
export interface HandleSummaryEntry {
  name: string;
  is_dir: boolean;
  size_bytes: number | null;
  // Populated by the server for directory children so viewers can peek
  // one level into an arrayed<T> layout (``<parent>/<element>/<file>``)
  // without a second summary round trip. Only immediate children; not
  // recursive. Absent for file entries and for directory entries the
  // server chose not to enrich (missing = "don't know", not "empty").
  children?: HandleSummaryEntry[];
  // True count of immediate children in this dir, even when ``children``
  // was truncated by the server's drill cap. Populated for the drilled
  // ``frames/`` subdir so the nested viewer's per-group badge shows the
  // real frame count (e.g. 100) rather than the cap (8).
  entry_count?: number;
}

export interface HandleSummary {
  handle_id: string;
  kind: "k4d" | "splatv" | "video" | "image" | "text" | "dir" | "unknown";
  tags: string[];
  storage: "dir" | "file";
  size_bytes: number | null;
  proxy_url: string;
  // Producing node's local absolute path (before workspace-root
  // stripping). Used by the Cobrowser "Open in Cocoder" button —
  // ``window.flops.showDocument`` needs the raw path, not a proxy URL.
  // See docs/cobrowser-integration.md.
  absolute_path: string;
  // Discriminated payload. For ``kind: "dir"`` the fields carry
  // ``entries`` / ``entry_count`` / ``total_size_bytes`` / ``truncated``.
  // Other kinds have their own field sets; the frontend only reads the
  // ones it needs.
  fields: {
    entries?: HandleSummaryEntry[];
    entry_count?: number;
    total_size_bytes?: number;
    truncated?: boolean;
    // Passthrough for other kinds.
    [k: string]: unknown;
  };
  // Number of top-level elements when the handle is arrayed (dir with
  // one subdir per element). Fills the edge chip's ``[N]`` size. Null
  // when the handle isn't arrayed or the server hasn't computed it.
  element_count?: number | null;
  // Tag-specific "inside one element" count — the ``(N)`` on the chip
  // (e.g. camera count in a ``colmap-cameras-txt`` file). Meaning is
  // per-tag; ``internal_count_kind`` names it so the tooltip can spell
  // it out ("7 cameras", "1024 points"). Null when unknown / unavailable.
  internal_count?: number | null;
  internal_count_kind?: string | null;
  // Multi-value labeled counts — supersedes internal_count when present.
  // Each item: { label: string; value: number }. Frontend suppresses
  // items with value=0 (e.g. ``colmap`` with no 3-D points yet).
  internal_count_items?: Array<{ label: string; value: number }> | null;
  // Per-dimension element counts, outer-first. Length matches the port's
  // arrayed depth: ``[100]`` for 1-D, ``[100, 21]`` for 2-D. Supersedes
  // ``element_count`` for multi-dim handles so the chip can render
  // ``image[frame:100][cam:21]``. Null when scalar or not yet computed.
  dim_sizes?: number[] | null;
  // Same resolved preview + dim_labels the ``/api/handles/{id}`` endpoint
  // returns — carried on the summary too so an agent picking the right
  // viewer doesn't need a second round trip.
  preview?: OutputPreviewSpec | null;
  dim_labels?: string[] | null;
}

export interface OutputPortSpec extends PortSpec {
  preview: OutputPreviewSpec | null;
  // Name of an input port on the SAME pack whose (effective) tags this
  // output mirrors. Set on generic utility packs (``arrayfy`` /
  // ``get-index``) where the element type is decided by the caller's
  // wiring. Null for packs whose output tags are self-contained.
  tags_from?: string | null;
  // Name of a ``list[str]`` param whose runtime value gives the dim
  // labels for this output (e.g. ``regroup.out`` → ``"output_dims"``).
  // Null for packs whose dim labels are statically declared in the
  // manifest. When non-null the frontend looks up
  // ``GraphNode.params[dim_labels_from]`` to determine the label list
  // before any handle materialises.
  dim_labels_from?: string | null;
  // Names an INPUT port on the SAME pack whose effective dim_labels
  // this output inherits (minus ``dim_labels_drop_outer`` outer layers).
  // Used by element-access packs (``get-index``) whose output tree
  // mirrors the input tree with the outermost layer collapsed. When
  // non-null the frontend walks the wire back to the upstream producer
  // (same recursion tags_from does) and drops the outer N labels.
  dim_labels_from_input?: string | null;
  // Number of outer dim layers to drop from the ``dim_labels_from_input``
  // source. Zero-index-aware: 0 = passthrough; 1 = ``get-index`` (picks
  // one element from the outermost dim). Ignored when
  // ``dim_labels_from_input`` is unset.
  dim_labels_drop_outer?: number | null;
}

export interface InputPortSpec extends PortSpec {
  /** Closed union of complete input shapes. Sources may match any one variant. */
  any_of?: PortTypeVariant[];
  content_dims_from?: string | null;
  inline?: boolean | null;
  inline_default?: unknown;
  /** Defaults to true; false relaxes axis names only, never collection depth or tags. */
  require_axis_label_match?: boolean;
  required: boolean;
}

export interface ParamGroupSpec {
  id: string;
  title: string;
  description?: string | null;
  collapsed?: boolean;
}

export interface ParamSpec {
  pinned?: boolean;
  group?: string | null;
  items?: string | null;
  min?: number | null;
  max?: number | null;
  values?: (string | number)[] | null;
  must_exist?: boolean | null;
  path_kind?: "any" | "file" | "directory" | null;
  type: string;
  default: unknown;
  description: string | null;
  optional: boolean;
}

export interface PackLocation {
  pack_dir: string;
  manifest_path: string;
  root_abs: string;
  source_dir: string;
  source_type: string;
  effective: boolean;
  manifest_hash: string;
  code_sha256?: string | null;
}

export interface CatalogPack {
  array_operation?: {kind: 'index' | 'slice' | 'length'; input: string; output: string};
  array_outputs_by_node?: Record<string, Record<string, {
    type_ref: string;
    type_identities: Record<string, {code_sha256: string; manifest_sha256: string; codec_sha256: string}>;
    access: {axis: string; element: string; element_storage: 'dir' | 'file'; sliceable: boolean};
  }>>;
  type_generation?: string;
  locations_by_node?: Record<string, PackLocation[]>;
  requires?: Record<string, unknown> | null;
  runtime?: {mode?: "conda" | "host"; env?: string | null} | null;
  node_environments?: Record<string, {runtime?: {mode?: "conda" | "host"; env?: string | null} | null; path?: string | null}>;
  environment_by_node?: Record<string, EnvironmentReport>;
  central?: {
    state: 'identical' | 'differs' | 'absent' | 'unknown';
    checked_at?: number | null;
    stale?: boolean;
    central_code_sha256?: string;
    yanked?: boolean;
    source?: string;
    reason?: string | null;
  };
  publication?: Record<string, unknown> | null;
  name: string;
  version: string;
  manifest_hash: string;
  code_sha256?: string | null;
  content?: {
    files: number; bytes: number; root_abs: string;
    hot?: {files: number; bytes: number} | null;
    cold?: {files: number; bytes: number; directories?: string[]} | null;
    excluded?: {files: number; bytes: number; top_level?: ContentTopLevel[]} | null;
    top_level?: ContentTopLevel[] | null;
    tree?: ContentTreeNode[] | null;
  } | null;
  node_ids: string[]; // compute nodes offering this pack
  description: string | null;
  category: string[];
  docs: string | null;
  // ⌘/Ctrl+click "Jump to source" target — the pack's core implementation
  // script. Relative paths resolve against the manifest.yaml's own directory;
  // absolute paths are used verbatim. Null for packs that don't declare one;
  // modifier+click then falls back to opening the pack directory.
  source_entry: string | null;
  root?: string;
  cold?: string[];
  // Absolute path of the manifest.yaml on the producing node. The
  // plain-click "Jump to source" target — no more ``{source_dir}/
  // {name}@{version}/manifest.yaml`` guessing. Null on legacy nodes.
  manifest_path?: string | null;
  // Which ``pack_dirs`` entry this pack was loaded from on the producing
  // node — may be a file (precise-file mode) or a directory. Lets the
  // palette / inspector show origin so a developer's ad-hoc pack is
  // visually distinguishable from vendored ones. See docs/writing-a-pack.md.
  source_dir?: string | null;
  inputs: Record<string, InputPortSpec>;
  outputs: Record<string, OutputPortSpec>;
  param_groups?: ParamGroupSpec[];
  params: Record<string, ParamSpec>;
  node_viewers?: NodeViewerSpec[];
  // Opt-in: a pack-owned viewer is the complete card-bottom UI, so do not
  // additionally render generic per-output artifact drawers. Defaults false.
  hide_default_output_previews?: boolean;
  // When true, this pack's exec is data-parallel over its arrayed inputs
  // and each node instance gets an "arrayed" checkbox in the Inspector
  // (see docs/pack-spec.md#arrayed-and-arrayable).
  arrayable?: boolean;
  // Recommendations copied only when creating a node; null/absent means 1.
  parallelism?: number | null;
  /** Deprecated catalog input; never used as a creation default. */
  batch_size?: number | null;
}

export interface NodeViewerSpec {
  id: string;
  title?: string | null;
  default?: boolean;
  renderer: "iframe";
  entry: string;
  history_output?: string | null;
  history_index?: string | null;
  live_globs?: string[];
}

export interface PreviewReadyPayload {
  job_id: string;
  preview_id: string;
  proxy_url: string;
  type: string;
  iteration?: number | null;
  node_id?: string | null;
}

// GET /api/handles/{id}
export interface HandleInfo {
  handle_id: string;
  node_id: string;
  storage: "dir" | "file";
  tags: string[];
  size_bytes: number | null;
  output_port_name: string | null;
  // Same-origin URL that the browser can GET / <video src=…> against.
  // For dir-storage handles you typically fetch a specific member by
  // appending ``/<member>`` to this URL.
  proxy_url: string;
  // Producing node's local absolute path — see HandleSummary above.
  absolute_path: string;
  // Non-null timestamp when the artifact was tombstoned via
  // DELETE /api/artifacts/{id}. The preview drawer skips the
  // <video>/<img> fetch and renders a "cleaned" placeholder instead
  // of a broken frame. See docs/artifacts.md.
  deleted_ts: number | null;
  // Resolved preview spec — the pack's explicit ``preview:`` if any,
  // otherwise the tag-registry inference from the runtime tags. Null
  // when neither matched (no viewer for this handle). Frontend keys
  // drawer promotion off this: a generic ``regroup.out`` handle wired
  // from ``image`` lands with ``{viewer:"image", member:"frame_000000.png"}``,
  // so its drawer opens as a viewer instead of the basic-info fallback.
  // See ``hololab.gateway.tag_viewers.infer_preview_for_output``.
  preview?: OutputPreviewSpec | null;
  // Producing port's declared ``dim_labels`` (outer→inner). Length =
  // arrayed depth: ``["frame"]`` = 1-D, ``["frame","cam"]`` = 2-D.
  // Null for legacy handles (no producing port on record) or ports
  // that declared none. Frontend prefers this over the catalog's
  // static ``dim_labels`` because a generic port's static value can
  // be placeholder strings (``["", ""]``).
  dim_labels?: string[] | null;
  // Per-dim element counts, outer-first (e.g. ``[100, 21]``). Measured
  // by the same helper the summary endpoint uses. Null for scalar or
  // file-storage handles, or ragged trees.
  dim_sizes?: number[] | null;
}

// ---------------------------------------------------------------------------
// Live compute-node metrics (WS node_metrics + GET /api/nodes/metrics/history)
// ---------------------------------------------------------------------------

export interface GpuMetricSample {
  index: number;
  util_percent: number | null;
  mem_used_mb: number | null;
  mem_total_mb: number | null;
  name: string | null;
}

// One resource sample. Every scalar is optional: when the node's
// probe can't read /proc/stat, /proc/meminfo, or nvidia-smi (missing
// binary, non-Linux, etc.) the corresponding field is null so the
// sparkline can skip the dot rather than plotting a fake zero.
export interface NodeMetrics {
  ts: number;
  node_id: string | null;
  cpu_percent: number | null;
  mem_used_gb: number | null;
  mem_total_gb: number | null;
  gpus: GpuMetricSample[];
}

// ---------------------------------------------------------------------------
// Compute nodes (GET /api/nodes)
// ---------------------------------------------------------------------------

export interface ComputeNode {
  intrinsics?: string[];
  node_id: string;
  node_name: string;
  gpu: GpuInfo;
  packs: PackInventoryEntry[];
  connected_ts: number;
  advertised_url: string | null;
  workspace_root: string | null;
  legacy_workspace_roots: string[];
  job_workspace_root?: boolean;
  // Cobrowser integration — Flops device id the operator configured on
  // this compute node's config.yaml. Null when unset. The frontend's
  // "Open in Cocoder" button reads this via ``compute nodes[node_id]``
  // and hands it to ``window.flops.showDocument`` as ``deviceId``. See
  // docs/cobrowser-integration.md.
  flops_executor_id: string | null;
  // Absolute path of the node's primary packs dir (``pack_dirs[0]``).
  // Consumed by the canvas node's "Jump to source" button to resolve
  // the fallback target ``{packs_dir}/{name}@{version}/manifest.yaml``.
  // Null only during a rolling upgrade before this node reconnected
  // on the new protocol. See docs/cobrowser-integration.md#jump-to-source.
  packs_dir: string | null;
  // Full ordered list of pack source directories the node scans. The
  // NodeSettingsDrawer renders + edits this list; adding an entry
  // registers a custom pack source without vendoring the pack into
  // the HoloLab repo. See docs/writing-a-pack.md.
  pack_dirs?: string[];
  install_destination?: string | null;
}

// Effective config the node reports via GET /api/nodes/{id}/config. The
// PATCH endpoint accepts a subset of these fields.
export interface NodeEffectiveConfig {
  node_name: string;
  workspace_root: string;
  legacy_workspace_roots: string[];
  file_server_host: string;
  file_server_port: number;
  advertised_url: string | null;
  // ``packs_dir`` is the legacy scalar (== ``pack_dirs[0]``). Modern
  // clients prefer ``pack_dirs``. Both are populated so an older
  // frontend loaded against a newer node still works.
  packs_dir: string | null;
  pack_dirs: string[];
  install_dir?: string | null;
  default_install_dir?: string;
  install_destination?: string | null;
  // Editable — Cobrowser integration. See docs/cobrowser-integration.md.
  flops_executor_id: string | null;
}

// ---------------------------------------------------------------------------
// Workflow graph (matches hololab/gateway/workflows.py WorkflowGraph)
// ---------------------------------------------------------------------------

// Per-output-port resolved type as returned by the backend on every
// graph GET. The gateway runs the same three resolvers validation uses
// at snapshot time (``effective_output_tags`` / ``effective_output_dim_labels``
// / ``effective_port_arrayed`` in workflows.py) so this carries the
// effective element type — not the manifest's raw ``["any"]`` — for
// generic-utility ports (``arrayfy`` / ``get-index`` / ``regroup``). The
// frontend edge chip reads this as ground truth so its resolver mirror
// (``effectiveOutputType`` in edgeLabels.ts) only has to fire for
// locally-mutated nodes that haven't been round-tripped through save
// yet. Absent on freshly-added palette drops (no backend view exists
// until autosave lands); the mirror kicks in for those.
export interface ResolvedOutputPort {
  tags: string[];
  arrayed: boolean;
  dim_labels: string[];
}

// One produced handle from a graph node's most recent run. The compact
// chip-facts view the backend serves inline on the graph payload — see
// ``latest_runs_for_workflow`` in gateway/workflows.py. Same shape the
// frontend edge chip reads out of ``getHandleSummary`` — the intent is
// that a cold canvas load doesn't need a per-edge summary round-trip
// to render ``image[cam:21]``; the counts arrive with the graph itself.
export interface LatestOutputHandle {
  handle_id: string;
  tags: string[];
  dim_labels: string[] | null;
  dim_sizes?: number[] | null;
  element_count?: number | null;
  internal_count?: number | null;
  internal_count_kind?: string | null;
  internal_count_items?: Array<{ label: string; value: number }> | null;
  deleted: boolean;
}

// Most recent job attributed to a graph node — populated on every
// workflow / snapshot / locate GET. Agents reading the graph get the
// same "what did the last run produce here?" answer the canvas edge
// chip does, no need to stitch snapshot + jobs + handles endpoints.
// ``output_handles`` is keyed by port name (matches SnapshotJob.output_handles
// on the wire, but with the chip facts inlined so no per-handle fetch
// is needed for the initial paint).
export interface LatestRun {
  job_id: string;
  snapshot_id: string | null;
  snapshot_created_ts: number | null;
  state: string;
  fail_reason: string | null;
  algorithm_name: string | null;
  algorithm_version: string | null;
  job_created_ts: number | null;
  output_handles: Record<string, LatestOutputHandle>;
}

export interface VariableDeclaration { type: "path" | "int" | "float" | "bool" | "string" | "code"; description?: string; default?: unknown; case_value_key?: string; }
export type VariableDeclarations = Record<string, VariableDeclaration>;

export interface ConditionalDecision {
  node_id: string;
  condition: string;
  status: "resolved" | "error" | "pending";
  result: boolean | null;
  selected_port: "true" | "false" | null;
  unselected_port: "true" | "false" | null;
  referenced_variables: string[];
  referenced_values: Record<string, unknown>;
  resolved_source: { node_id: string; port: string } | null;
  error: string | null;
  active?: boolean;
  cache_state?: "fresh" | "stale" | "uncached";
}

export interface CachedIfSelection {
  node_id: string;
  case_id: string;
  condition_expr: string;
  input_signature: string;
  status: "resolved" | "error" | "pending";
  decision: ConditionalDecision;
  updated_ts: number;
}

export interface ConditionalRouting {
  decisions: Record<string, ConditionalDecision>;
  active_nodes: string[];
  inactive_nodes: string[];
  inactive_edges: string[];
}

export interface GraphNode {
  code_identity?: Record<string, unknown> | null;
  interface_snapshot?: import("./canvas/interfaceSnapshot").InterfaceSnapshot;
  local_params?: string[];
  param_bindings?: Record<string, string>;
  id: string;
  // Missing means algorithm for graphs saved before view/comment cards shipped.
  kind?: "algorithm" | "view" | "comment" | "intrinsic";
  operation?: "array-assemble" | "constant-float-array" | "constant-vec3-array" | "if" | "portal-in" | "portal-out";
  conditional?: ConditionalDecision | null;
  portal?: {
    role: "in" | "out";
    outputs?: string[];
    connected?: boolean;
    portal_id?: string | null;
    valid?: boolean;
    error?: string | null;
    resolved_source?: { node_id: string; port: string } | null;
    active?: boolean;
  } | null;
  assembly?: import("./canvas/assembly").AssemblyConfig;
  algorithm_name: string;
  algorithm_version: string;
  position: { x: number; y: number };
  params: Record<string, unknown>;
  port_values?: Record<string, unknown>;
  device?: string;
  assigned_node_id: string | null;
  // Structural — when the pack is ``arrayable``, this checkbox promotes
  // every non-arrayed port to arrayed at wire time and fan-outs at
  // dispatch time. Default false leaves pre-arrayed behavior intact.
  // See docs/pack-spec.md#arrayed-and-arrayable.
  arrayed_toggle?: boolean;
  // Structural — upper bound on concurrent shard dispatch for this
  // node's fan-out. Default 1 = serial (pre-pool behavior). Effective
  // concurrency = min(parallelism, node daemon max_concurrent_jobs).
  // Only meaningful when arrayed_toggle is true on an arrayable pack.
  parallelism?: number;
  // Deprecated input only; ignored and omitted from new saves.
  batch_size?: number;
  // Cosmetic (observer-only) field. Name of the output port whose
  // preview drawer is expanded; null when the drawer is closed.
  // Never affects dispatch — see the cosmetic/structural table in
  // docs/workflow-schema.md.
  preview_open?: string | null;
  // Cosmetic (observer-only) field. Optional plain-text comment displayed
  // above the node card; null/empty does not render.
  comment?: string | null;
  // Server-computed resolved output types keyed by port name. Populated
  // by every graph GET (workflows / snapshots / locate). Read-only —
  // clients that POST a graph back can leave this field on the payload;
  // the gateway silently drops it (``exclude=True`` on GraphNode).
  resolved_outputs?: Record<string, ResolvedOutputPort>;
  // Read-only, backend-resolved port declarations.  They are recomputed on
  // every graph read, but let a historical node be compared to an upgrade
  // target even after its original pack leaves the local catalog.
  port_types?: unknown;
  // Most recent run for this graph node (across all snapshots for a
  // workflow-scoped GET, or within the snapshot for a snapshot-scoped
  // GET). ``null`` when the node has never dispatched. Read-only —
  // silently dropped on writes like ``resolved_outputs``.
  latest_run?: LatestRun | null;
  // View-node-only cosmetic fields. A view deliberately has no output.
  view_type?: "artifact-preview";
  title?: string | null;
}

export interface GraphEdge {
  [key: string]: unknown;
  id: string;
  source: string;
  sourceHandle: string;
  target: string;
  targetHandle: string;
}

export interface WorkflowGraph {
  recipe_dependencies?: Record<string, unknown>[];
  variables?: VariableDeclarations;
  variable_values?: Record<string, unknown>;
  execution?: { resolved_variables?: Record<string, unknown>; [key: string]: unknown };
  /** Cosmetic, scoped to algorithm name@version; frozen with snapshots. */
  pinned_params?: Record<string, string[]>;
  case_preview_nodes?: CasePreviewNodes;
  nodes: GraphNode[];
  edges: GraphEdge[];
}

// ---------------------------------------------------------------------------
// Run history (GET /api/workflows/{id}/runs, GET /api/snapshots/{id})
// ---------------------------------------------------------------------------

export interface RunSummaryRow {
  snapshot_id: string;
  workflow_id: string;
  case_id?: string | null;
  version_id?: string | null;
  parent_snapshot_id?: string | null;
  target_node_id?: string | null;
  created_ts: number;
  node_count: number;
  job_count: number;
  // Map of job state name → count (only states that appear are present).
  state_counts: Record<string, number>;
  // Roll-up used for the row's coloured pip. Same vocabulary as job
  // states plus "pending" for snapshots whose jobs haven't started yet.
  state: string;
  // DB-cheap artifact count for this run: {total, deleted}. Powers the
  // "N missing" chip on the run row. Live liveness (alive/dead) is not
  // stat'd here — the Artifacts page opts into that separately.
  artifact_counts?: { total?: number; deleted?: number };
  // V12 user annotations. Optional so pre-migration / old-backend clients
  // degrade safely (undefined = not favorited, no note).
  favorite?: boolean;
  note?: string | null;
}

// One job as it appears inside a snapshot detail. Wider than
// RecentJobRow because the read-only run view wants params + input
// handles too, so the user can see "what were the frozen inputs?".
export interface SnapshotJob {
  /** WS rows lack frozen parameters until hydrated by REST. */
  analysis_params_pending?: boolean;
  job_id: string;
  workflow_id: string;
  node_id: string | null;
  graph_node_id: string | null;
  algorithm_name: string;
  algorithm_version: string;
  state: string;
  progress: { current: number; total: number } | null;
  fail_reason: string | null;
  fail_exit_code: number | null;
  fail_message: string | null;
  params: Record<string, unknown>;
  input_handles: Record<string, string>;
  // Named output handles produced by this job, port_name -> handle_id.
  // Null when the job produced no named outputs (matches the JobUpdate
  // WS payload's convention). Powers preview drawers on the read-only
  // snapshot canvas the same way live output_handles do for the draft.
  output_handles: Record<string, string> | null;
  // DB-cheap liveness for each output handle. Values: "deleted" (user
  // cleaned it via the Artifacts page) or "pending" (FS truth not
  // checked). The inspector renders a badge so preview buttons for
  // deleted rows are visibly disabled instead of silently 404ing.
  // Missing key = no handle for that port (older records).
  output_handle_states?: Record<string, string>;
  // Rerun-from-node inheritance marker: non-null means this row's
  // output_handles are inherited from the original job. UI can render
  // "reused" instead of "done".
  reused_from_job_id?: string | null;
  started_ts?: number | null;
  // Fan-out linkage: set on shard jobs, null on the parent and non-fan-out
  // jobs. Used by aggregateJobsToRuntime to exclude the parent coordinator
  // from the shard count/progress so "100/100" is shown instead of "101/101".
  parent_job_id?: string | null;
  shard_element_id?: string | null;
  // Planned shard count on the fan-out *parent* row. Frontend prefers this
  // over ``shards.length`` so the progress denominator is fixed from the
  // first frame (shards are lazily created — counting rows would inflate
  // the total as new ones arrive).
  expected_shards?: number | null;
  // Set on batched shards — the full element list this shard covers.
  // See JobUpdatePayload.shard_element_ids.
  shard_element_ids?: string[] | null;
  created_ts: number;
  updated_ts: number;
}

export interface PublicationNote {
  name: string;
  version: string;
  source: string;
  code_sha256: string;
}

export type CasePreviewRole = "input" | "output";
export type CasePreviewNodes = Partial<Record<CasePreviewRole, string>>;

export interface SnapshotDetail {
  snapshot_cosmetics_atomic?: boolean;
  parent_snapshot_id?: string | null;
  case_id?: string | null;
  case_evidence?: {
    attempt_id: string;
    version_id: string;
    batch_id: string;
    revision: string;
    mode: "full" | "incremental" | "manual";
    target_node_id?: string | null;
    inherited_nodes: {
      graph_node_id: string;
      job_id: string;
      source_snapshot_id: string;
      source_version_id: string;
      origin_snapshot_id: string;
      origin_version_id: string;
      witness_sha256: string;
    }[];
  } | null;
  variable_evidence?: {status: string; local_values?: Record<string, unknown>; resolved_values?: Record<string, unknown>; parameter_bindings?: Record<string, Record<string, string>>} | null;
  conditional_routing?: ConditionalRouting | null;
  published_as?: Record<string, PublicationNote[]>;
  code_evidence?: Record<string, {
    status: "recorded" | "unrecorded";
    code_identity: Record<string, unknown> | null;
    effective_params: Record<string, unknown>;
  }>;
  preparation_error?: string | null;
  snapshot_id: string;
  workflow_id: string;
  created_ts: number;
  graph: WorkflowGraph;
  jobs: SnapshotJob[];
}

// GET /api/snapshots/{sid}/deletion-preview — impact of a would-be delete.
// ``blocked`` = a job is still non-terminal; the DELETE endpoint will 409.
// Powers the confirmation modal on the Run History right-click menu so the
// operator sees "N artifacts kept (still shared), K to be removed, B bytes
// freed" before committing.
export interface SnapshotDeletionPreview {
  snapshot_id: string;
  workflow_id: string;
  job_count: number;
  live_jobs: { job_id: string; state: string; algorithm_name: string }[];
  blocked: boolean;
  artifacts: {
    exclusive_count: number;
    shared_count: number;
    exclusive_bytes: number;
    // Exclusive storage already gone from disk (removed outside HoloLab);
    // deleting only tombstones it. Null/absent = node not asked (unknown).
    missing_count?: number | null;
    reclaimable_bytes?: number | null;
  };
  jobs: { exclusive_count: number; shared_count: number };
}

// DELETE /api/snapshots/{sid} — response. ``state: "gone"`` means the row
// was already deleted (idempotent second click / two-tab race). Otherwise
// ``state: "deleted"`` and the counters describe the ref-count outcome.
export interface SnapshotDeleteResult {
  snapshot_id: string;
  workflow_id?: string | null;
  state: "deleted" | "gone";
  jobs_removed?: number;
  jobs_kept_shared?: number;
  artifacts_removed_from_disk?: number;
  artifacts_tombstoned_only?: number;
  artifacts_kept_shared?: number;
  freed_bytes?: number;
}

// GET /api/jobs/{job_id}/log — mirrors ``LogTail`` in gateway/models.py.
// The panel's log viewer asks for a big-but-bounded tail (~10k lines) and
// the server returns them in append order (oldest first) so an auto-scroll
// to the bottom shows the tail of the run — matching what the user would
// have seen if they'd watched stdout live.
export interface LogLine {
  stream: "stdout" | "stderr";
  line: string;
  ts: number;
}

export interface LogTail {
  job_id: string;
  lines: LogLine[];
  total_returned: number;
  truncated: boolean;
}

// GET /api/jobs/{job_id} — full job detail (RecentJobRow + params +
// input/output handles + fail_message + fail_exit_code). The log viewer fetches
// this to show ``fail_message`` (the panel row only carries ``fail_reason``).
export interface JobDetail {
  published_as?: PublicationNote[];
  code_identity?: Record<string, unknown> | null;
  job_id: string;
  workflow_id: string | null;
  snapshot_id: string | null;
  graph_node_id: string | null;
  node_id: string | null;
  algorithm_name: string;
  algorithm_version: string;
  state: string;
  progress: { current: number; total: number } | null;
  fail_reason: string | null;
  fail_exit_code: number | null;
  fail_message: string | null;
  params: Record<string, unknown>;
  input_handles: Record<string, string>;
  output_handles: Record<string, string>;
  created_ts: number;
  updated_ts: number;
}
