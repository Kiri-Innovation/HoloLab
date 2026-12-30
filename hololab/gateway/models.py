"""Typed API response models.

FastAPI already auto-generates OpenAPI from route return annotations, but
until now the endpoints returned ``dict[str, Any]`` — the spec advertised
"object" everywhere, which is agent-hostile (they can't tell what fields
to expect). This module defines the response models the endpoints hand
back so ``/openapi.json`` becomes a real machine-readable contract.

Kept as plain pydantic models rather than SQLAlchemy / dataclass hybrids
so a change here is one file to edit and the JSON shape is obvious.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hololab.gateway.port_type_ir import PortTypes
from hololab.gateway.type_observation import InternalCountItem, RuntimeObservation
from hololab.manifest.schema import OutputPreview
from hololab.protocol.messages import PackLocation

# ---------------------------------------------------------------------------
# Meta / health
# ---------------------------------------------------------------------------


class HealthResponse(BaseModel):
    status: str = Field(examples=["ok"])
    version: str = Field(examples=["0.0.1"])
    protocol_v_min: int
    protocol_v_max: int
    ts: float = Field(description="Server epoch time at the moment of the response.")


# ---------------------------------------------------------------------------
# Nodes + packs
# ---------------------------------------------------------------------------


class GpuInfoOut(BaseModel):
    count: int = 0
    total_vram_gb: float | None = None
    name: str | None = None
    driver_version: str | None = None
    cuda_version: str | None = None


class PackInventoryEntryOut(BaseModel):
    name: str
    version: str
    manifest_hash: str
    manifest_path: str | None = Field(
        default=None,
        description=(
            "Absolute path of the manifest.yaml on the producing node. "
            "The 'Jump to source' button opens this directly. Null on "
            "legacy nodes that pre-date the polymorphic pack_dirs "
            "protocol."
        ),
    )
    source_dir: str | None = Field(
        default=None,
        description=(
            "Which entry from the producing node's ``pack_dirs`` list "
            "this pack was loaded from — may be a file (precise-file "
            "mode) or a directory. Null on nodes that pre-date the "
            "multi-pack-source protocol. See docs/writing-a-pack.md."
        ),
    )


class NodeInfo(BaseModel):
    intrinsics: list[str] = Field(default_factory=list)
    node_id: str
    node_name: str
    gpu: GpuInfoOut
    packs: list[PackInventoryEntryOut]
    connected_ts: float
    advertised_url: str | None = None
    workspace_root: str | None = Field(
        default=None,
        description="Primary artifact root on the node — where new job workspaces land.",
    )
    legacy_workspace_roots: list[str] = Field(
        default_factory=list,
        description=(
            "Additional workspace roots the node's file server searches "
            "(historical roots and per-workflow artifact storage roots)."
        ),
    )
    job_workspace_root: bool = Field(
        default=False,
        description="Whether this compute node supports per-workflow artifact storage root overrides.",
    )
    flops_executor_id: str | None = Field(
        default=None,
        description=(
            "Cobrowser device id the operator configured for this node "
            "(see docs/cobrowser-integration.md). Null when unset — the "
            "frontend's 'Open in Cocoder' button then shows the guide "
            "callout instead of calling ``window.flops.showDocument``."
        ),
    )
    packs_dir: str | None = Field(
        default=None,
        description=(
            "Absolute path of the node's primary packs directory "
            "(``pack_dirs[0]``). Consumed by the frontend's per-node "
            "'Jump to source' button to compute "
            "``{packs_dir}/{name}@{version}/manifest.yaml`` (fallback "
            "when the pack declares no ``source_entry``). See "
            "docs/cobrowser-integration.md#jump-to-source."
        ),
    )
    install_destination: str | None = None
    pack_dirs: list[str] = Field(
        default_factory=list,
        description=(
            "Full ordered list of directories this node scans for "
            "packs. First entry is the primary. Multiple entries let "
            "a developer register a custom pack source (ComfyUI "
            "custom_nodes style) without vendoring — see "
            "docs/writing-a-pack.md."
        ),
    )


class PackRow(BaseModel):
    """One row from the persisted ``packs`` table view."""

    node_id: str
    name: str
    version: str
    manifest_hash: str
    node_name: str | None = None
    online: bool = False


class PortSpecOut(BaseModel):
    """Input port signature from the pack catalog."""

    tags: list[str]
    required: bool = True
    inline: bool | None = None
    inline_default: Any = None
    storage: str = "dir"
    description: str | None = None
    arrayed: bool = False
    scalar: bool = False
    dim_labels: list[str] = Field(default_factory=list)


class OutputPortSpecOut(BaseModel):
    """Output port signature (adds ``preview`` over :class:`PortSpecOut`)."""

    tags: list[str]
    storage: str = "dir"
    description: str | None = None
    preview: dict[str, Any] | None = None
    arrayed: bool = False
    scalar: bool = False
    tags_from: str | None = None
    dim_labels: list[str] = Field(default_factory=list)


class ParamGroupSpecOut(BaseModel):
    id: str
    title: str
    description: str | None = None
    collapsed: bool = False


class ParamSpecOut(BaseModel):
    pinned: bool = False
    group: str | None = None
    items: str | None = None
    min: float | int | None = None
    max: float | int | None = None
    values: list[Any] | None = None
    must_exist: bool | None = None
    path_kind: Literal["any", "file", "directory"] | None = None
    type: str
    default: Any | None = None
    description: str | None = None
    optional: bool = False


class PackContentOut(BaseModel):
    files: int
    bytes: int
    root_abs: str
    hot: dict[str, Any] | None = None
    cold: dict[str, Any] | None = None
    excluded: dict[str, Any] | None = None
    top_level: list[dict[str, Any]] | None = None
    tree: list[dict[str, Any]] | None = None


class CatalogPackEntry(BaseModel):
    locations_by_node: dict[str, list[PackLocation]] = Field(default_factory=dict)
    publication: dict[str, Any] | None = None
    code_sha256: str | None = None
    content: PackContentOut | None = None
    root: str = "."
    cold: list[str] = Field(default_factory=list)
    requires: dict[str, Any] | None = None
    runtime: dict[str, Any] | None = None
    # Per executable node: runtime declaration plus the node-local resolved
    # prefix. The absolute path is never a package-global fact.
    node_environments: dict[str, dict[str, Any]] = Field(default_factory=dict)

    """One deduped entry in ``GET /api/pack-catalog``."""

    name: str
    version: str
    manifest_hash: str
    node_ids: list[str] = Field(description="Currently-online nodes offering this pack.")
    description: str | None = None
    category: list[str] = Field(default_factory=list)
    docs: str | None = None
    source_entry: str | None = Field(
        default=None,
        description=(
            "⌘/Ctrl+click 'Jump to source' target — the pack's core "
            "implementation script. Relative paths resolve against the "
            "manifest.yaml's own directory; absolute paths are used "
            "verbatim. Null for packs that don't declare one "
            "(modifier+click falls back to the pack directory). See "
            "docs/cobrowser-integration.md#jump-to-source."
        ),
    )
    manifest_path: str | None = Field(
        default=None,
        description=(
            "Absolute path of the manifest.yaml on the producing node. "
            "The 'Jump to source' button opens this directly. Null on "
            "legacy nodes that pre-date the polymorphic pack_dirs protocol."
        ),
    )
    source_dir: str | None = Field(
        default=None,
        description=(
            "Absolute path of the pack source directory this pack was "
            "loaded from — one of the entries in the producing node's "
            "``pack_dirs`` list. Lets the frontend show 'from /home/"
            "dev/my-packs' next to a pack in the palette so an "
            "operator can tell an ad-hoc user pack from a vendored one."
        ),
    )
    inputs: dict[str, PortSpecOut] = Field(default_factory=dict)
    outputs: dict[str, OutputPortSpecOut] = Field(default_factory=dict)
    param_groups: list[ParamGroupSpecOut] = Field(default_factory=list)
    params: dict[str, ParamSpecOut] = Field(default_factory=dict)
    arrayable: bool = Field(
        default=False,
        description=(
            "When true, this pack's exec is data-parallel over its arrayed "
            "inputs and the canvas shows an ``arrayed`` checkbox on each "
            "node instance. See docs/pack-spec.md#arrayed-and-arrayable."
        ),
    )
    parallelism: int | None = Field(
        default=None,
        ge=1,
        description="Recommended parallelism copied at node creation; not a runtime constraint.",
    )
    batch_size: int | None = Field(
        default=None,
        ge=1,
        exclude=True,
        description="Deprecated compatibility field; canvas batching has been removed.",
    )


# ---------------------------------------------------------------------------
# Handles
# ---------------------------------------------------------------------------


class HandleInfo(BaseModel):
    handle_id: str
    node_id: str
    storage: str = Field(examples=["file", "dir"])
    tags: list[str]
    size_bytes: int | None = None
    output_port_name: str | None = None
    proxy_url: str = Field(
        description="Same-origin URL through the gateway proxy — no direct node access needed."
    )
    absolute_path: str = Field(
        description=(
            "The handle's absolute path on the producing node's filesystem. "
            "Needed by the Cobrowser 'Open in Cocoder' button, which asks the "
            "Flops host to open a *local* file — a proxy URL wouldn't do. "
            "See docs/cobrowser-integration.md."
        ),
    )
    deleted_ts: float | None = Field(
        default=None,
        description=(
            "Unix-seconds timestamp when this handle was tombstoned via "
            "DELETE /api/artifacts/{handle_id}. Non-null ⇒ on-disk file is "
            "gone; the preview drawer skips the <video>/<img> fetch and "
            "renders the 'artifact cleaned' placeholder + a run-this-node "
            "button instead of a broken preview. See docs/artifacts.md."
        ),
    )
    preview: OutputPreview | None = Field(
        default=None,
        description=(
            "Resolved preview spec: the pack's explicit ``preview:`` block if "
            "declared, otherwise the entry inferred from the (resolved) tags "
            "via scanned type declarations. Frontend keys drawer promotion off "
            "this — a generic ``regroup.out`` handle wired from an ``image`` "
            "source lands here as ``{viewer: image, member: frame_000000.png}`` "
            "so its drawer opens as a viewer instead of the basic-info fallback."
        ),
    )
    dim_labels: list[str] | None = Field(
        default=None,
        description=(
            "Producing port's declared ``dim_labels`` (outer→inner). Length = "
            "arrayed depth. Null when no producing port is known (legacy "
            "handles pre-relocation) or the port declared none."
        ),
    )
    dim_sizes: list[int] | None = Field(
        default=None,
        description=(
            "Per-dim element counts, outer-first (e.g. ``[100, 21]``). Measured "
            "by walking the handle's dir tree ``len(dim_labels)`` levels. Same "
            "helper as the summary endpoint, so both fields stay consistent. "
            "Null for scalar or file-storage handles, or ragged trees. Ragged "
            "axis bounds remain available in structured runtime_shape evidence."
        ),
    )


class HandleSummary(BaseModel):
    """Server-side parsed metadata for one handle.

    The intent: an agent asks "what's in this handle?" and gets structured
    fields (gaussians count, texture dims, video duration, image dims,
    directory listing) without downloading the payload. ``kind`` names
    which schema is present under ``fields``; ``proxy_url`` is always
    included so the caller can still stream bytes if it wants them.
    """

    model_config = ConfigDict(extra="allow")

    runtime_shape: RuntimeObservation | None = None
    handle_id: str
    kind: str = Field(description="Summary variant: splatv | video | image | text | dir | unknown.")
    tags: list[str]
    storage: str
    size_bytes: int | None = None
    proxy_url: str
    absolute_path: str = Field(
        description=(
            "Same as HandleInfo.absolute_path — the producing node's local "
            "filesystem path, for the Cobrowser 'Open in Cocoder' flow."
        ),
    )
    fields: dict[str, Any] = Field(
        default_factory=dict,
        description="Kind-specific structured metadata; empty for 'unknown'.",
    )
    element_count: int | None = Field(
        default=None,
        description=(
            "Top-level element count when the handle is arrayed (dir with "
            "one subdir per element). Fills the edge chip's ``[N]``. Null "
            "when the handle isn't arrayed or the server didn't compute it. "
            "Equal to ``dim_sizes[0]`` when both are set — retained as the "
            "existing single-dim wire contract."
        ),
    )
    dim_sizes: list[int] | None = Field(
        default=None,
        description=(
            "Per-dimension element counts for arrayed handles, outer dim "
            "first (e.g. ``[100, 21]`` for a frame x cam handle). Length "
            "matches the port's ``dim_labels`` — walked ``len(dim_labels)`` "
            "levels deep and reports the branching factor at each level. "
            "Single-layer handles get ``[N]``; scalar handles get null."
        ),
    )
    internal_count: int | None = Field(
        default=None,
        description=(
            "Tag-specific inner count — the ``(N)`` next to the chip's "
            "``[N]``. Meaning is per-tag (cameras.txt rows, points3D rows, "
            "splatv camera_count). Sampled from the FIRST element of an "
            "arrayed handle only; never walked."
        ),
    )
    internal_count_kind: str | None = Field(
        default=None,
        description="Human-readable name for :attr:`internal_count`; null when unset.",
    )
    internal_count_items: list[InternalCountItem] | None = Field(
        default=None,
        description=(
            "Multi-value labeled internal counts. Supersedes ``internal_count`` "
            "when present. Each item: ``{label: str, value: int}`` (e.g. "
            "``{'label': 'cam', 'value': 21}``). Frontend renders "
            "``(cam:21 point:6685)``; items with value=0 are suppressed."
        ),
    )
    preview: OutputPreview | None = Field(
        default=None,
        description=(
            "Same resolved preview spec as :attr:`HandleInfo.preview` — carried "
            "on the summary too so agents can pick the right viewer without a "
            "second /api/handles/{id} round trip."
        ),
    )
    dim_labels: list[str] | None = Field(
        default=None,
        description=(
            "Producing port's declared ``dim_labels`` (outer→inner). Same "
            "field as :attr:`HandleInfo.dim_labels`; paired with ``dim_sizes`` "
            "so the frontend can render ``[frame:100][cam:21]`` chips."
        ),
    )


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------


class Progress(BaseModel):
    current: int
    total: int


class JobRow(BaseModel):
    """Compact job row for list endpoints."""

    job_id: str
    workflow_id: str
    snapshot_id: str | None = None
    case_id: str | None = None
    node_id: str | None = None
    graph_node_id: str | None = None
    algorithm_name: str
    algorithm_version: str
    state: str = Field(
        description="pending | assigned | running | done | failed | cancelled | orphaned"
    )
    progress: Progress | None = None
    fail_reason: str | None = None
    created_ts: float
    updated_ts: float
    started_ts: float | None = None
    # Fan-out shard bookkeeping. Non-null on shards → the frontend groups
    # them under the parent row in Recent Jobs; ``shard_element_id`` is
    # the display label for each shard's expanded sub-row. Under
    # batching (Candidate A) ``shard_element_id`` is the first element
    # in the shard's batch — ``shard_element_ids`` (below) carries the
    # full list when the shard covers more than one element.
    parent_job_id: str | None = None
    shard_element_id: str | None = None
    shard_element_ids: list[str] | None = None
    # Non-null on the fan-out *parent* row — the planned shard count fixed
    # at fan-out start. Frontend uses it as the progress denominator so
    # the display doesn't grow as lazily-created shard rows arrive.
    expected_shards: int | None = None


class JobDetail(JobRow):
    published_as: list[dict[str, Any]] = Field(default_factory=list)
    code_identity: dict[str, Any] | None = None

    """Full job detail for ``GET /api/jobs/{id}``."""

    params: dict[str, Any] = Field(default_factory=dict)
    input_handles: dict[str, str] = Field(default_factory=dict)
    # Produced handles keyed by output port.  A job is the producer; this
    # deliberately does not imply that a graph-node *owns* these artifacts.
    output_handles: dict[str, str] = Field(default_factory=dict)
    fail_exit_code: int | None = None
    fail_message: str | None = None


class LogLine(BaseModel):
    stream: str = Field(description="stdout | stderr")
    line: str
    ts: float


class LogTail(BaseModel):
    job_id: str
    lines: list[LogLine]
    total_returned: int
    truncated: bool = Field(
        description=(
            "True when the tail didn't reach the beginning — there are more lines "
            "not returned. Increase ``n`` if you need them."
        )
    )


# ---------------------------------------------------------------------------
# Workflows / snapshots
# ---------------------------------------------------------------------------


class ResolvedOutputPort(BaseModel):
    """Runtime-resolved type of one output port on one graph node.

    Populated by :func:`hololab.gateway.workflows.agent_graph_dict` when
    the endpoint has a pack catalog handy. Mirrors the three resolvers
    validation runs at snapshot time (``effective_output_tags``,
    ``effective_output_dim_labels``, ``effective_port_arrayed``) so
    agents inspecting the graph — and the canvas rendering it — see the
    same effective element type the scheduler will store on the emitted
    handle, not the manifest's raw ``["any"]`` declaration for
    ``tags_from`` / ``dim_labels_from`` ports.
    """

    tags: list[str]
    arrayed: bool
    dim_labels: list[str]


class LatestOutputHandleOut(BaseModel):
    """One produced handle from a graph node's most recent run.

    Compact chip-facts view — the same fields the frontend edge chip
    consumes for its ``image[cam:21] (7)`` label:
      * ``handle_id`` — for downloads / previews / summary drill.
      * ``tags`` — resolved tags stored on the handle at register time
        (``["image"]``, not ``["any"]`` even for generic-utility ports).
      * ``dim_labels`` — the producing port's declared labels, outer
        first. ``None`` when the port declared none.
      * ``dim_sizes`` — per-dim element counts, outer first. Present
        for arrayed dir-storage handles where the tree is uniform; the
        chip renders ``[cam:21][frame:100]`` from this.
      * ``element_count`` — 1-D convenience field == ``dim_sizes[0]``
        when both are set.
      * ``internal_count`` + ``internal_count_kind`` — tag-specific
        inside-one-element count (e.g. camera count in a
        ``colmap-cameras-txt`` file). Used for the chip's ``(N)`` badge.
      * ``internal_count_items`` — multi-value labeled counts
        (``[{label: "pts", value: 8021}, ...]``) that supersede
        ``internal_count`` when present.
      * ``deleted`` — tombstoned via ``DELETE /api/artifacts/{id}``.
        Frontend renders the chip in the "cleaned" style.
    """

    runtime_shape: RuntimeObservation | None = None
    handle_id: str
    tags: list[str]
    dim_labels: list[str] | None = None
    dim_sizes: list[int] | None = None
    element_count: int | None = None
    internal_count: int | None = None
    internal_count_kind: str | None = None
    internal_count_items: list[InternalCountItem] | None = None
    deleted: bool = False


class LatestRunOut(BaseModel):
    """Most recent run attributed to one graph node.

    Populated by
    :func:`hololab.gateway.workflows.latest_runs_for_workflow` /
    :func:`hololab.gateway.workflows.latest_runs_for_snapshot`. The
    intent: "an agent reading the graph should see what the last run
    left at every slot without having to fetch snapshot + jobs +
    handles + summaries by hand." Same data the canvas edge chip
    displays — single source of truth.

    Nodes that have never run leave ``latest_run: null`` on the graph
    payload. Nodes whose latest job is still in flight report the
    current in-flight state; ``output_handles`` will be empty until the
    job transitions to done.
    """

    job_id: str
    snapshot_id: str | None = None
    snapshot_created_ts: float | None = None
    state: str
    fail_reason: str | None = None
    algorithm_name: str | None = None
    algorithm_version: str | None = None
    job_created_ts: float | None = None
    output_handles: dict[str, LatestOutputHandleOut] = Field(default_factory=dict)


class GraphNodeOut(BaseModel):
    interface_snapshot: dict[str, Any] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    code_identity: dict[str, Any] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    local_params: list[str] = Field(default_factory=list)
    param_bindings: dict[str, str] = Field(default_factory=dict)
    constant: dict[str, Any] | None = Field(default=None, exclude_if=lambda value: value is None)
    conditional: dict[str, Any] | None = Field(default=None, exclude_if=lambda value: value is None)
    portal: dict[str, Any] | None = Field(default=None, exclude_if=lambda value: value is None)
    operation: str | None = None
    assembly: dict[str, Any] | None = None
    id: str
    kind: str = "algorithm"
    # ``kind: view`` is a genuine discriminator, not an algorithm with a
    # null identity.  Keep omitted view identities omitted while preserving
    # the response's established null semantics for unrelated fields.
    algorithm_name: str | None = Field(default=None, exclude_if=lambda value: value is None)
    algorithm_version: str | None = Field(default=None, exclude_if=lambda value: value is None)
    view_type: str | None = None
    title: str | None = None
    position: dict[str, float] = Field(default_factory=lambda: {"x": 0.0, "y": 0.0})
    params: dict[str, Any] = Field(default_factory=dict)
    port_values: dict[str, Any] = Field(default_factory=dict)
    device: str | None = Field(default=None, exclude_if=lambda value: value is None)
    assigned_node_id: str | None = None
    # Structural — when the pack is ``arrayable``, this per-node checkbox
    # promotes non-arrayed ports to arrayed at wire time and fan-outs at
    # dispatch time. See docs/pack-spec.md#arrayed-and-arrayable.
    arrayed_toggle: bool = False
    # Structural — upper bound on concurrent shard dispatch for this node's
    # fan-out. Default 1 = serial (pre-pool behavior). See GraphNode in
    # gateway/workflows.py for the full semantics.
    parallelism: int = Field(default=1, ge=1)
    # Legacy input accepted but never emitted. GraphNode normalizes it to 1.
    batch_size: int = Field(default=1, ge=1, exclude=True)

    @field_validator("batch_size")
    @classmethod
    def ignore_legacy_batch_size(cls, value: int) -> int:
        return 1

    # Cosmetic — persisted with the workflow graph so the frontend can
    # hydrate its preview-drawer state without a separate round-trip.
    # See docs/workflow-schema.md for the cosmetic/structural boundary.
    preview_open: str | None = None
    # Cosmetic — optional plain-text comment displayed above the node card.
    comment: str | None = None
    # Backend-resolved output-port types keyed by port name. Present on
    # graph responses (``/api/workflows/{id}``, ``/api/snapshots/{id}``,
    # ``/api/locate``) so agents and the frontend chip get the effective
    # ``tags`` / ``arrayed`` / ``dim_labels`` for every ``tags_from`` /
    # ``dim_labels_from`` port without re-walking the wire themselves.
    # Omitted on request bodies (POST /api/workflows) — clients don't
    # send it, the server computes it from the catalog on every read.
    resolved_outputs: dict[str, ResolvedOutputPort] | None = None
    port_types: PortTypes | None = None
    # Most recent run attributed to this graph node. ``null`` when the
    # node has never dispatched. On workflow GETs this is the latest
    # across ALL snapshots for the workflow; on snapshot GETs it is
    # scoped to that snapshot's own generation. See LatestRunOut for
    # the shape. Same data the canvas edge chip reads — the field
    # exists so agents don't have to stitch snapshot + jobs + handles
    # + summary endpoints themselves to see "what did this node emit
    # last?".
    latest_run: LatestRunOut | None = None


class GraphEdgeOut(BaseModel):
    """Edge with algorithm names denormalized so an agent can read
    ``source_label[sourceHandle] → target_label[targetHandle]`` without
    cross-referencing the node array."""

    model_config = ConfigDict(extra="allow")

    id: str
    source: str
    sourceHandle: str
    target: str
    targetHandle: str
    source_label: str | None = Field(
        default=None,
        description="Algorithm name of the source node. Denormalized for agent readability.",
    )
    target_label: str | None = Field(
        default=None,
        description="Algorithm name of the target node.",
    )


class WorkflowGraphOut(BaseModel):
    """Agent-shaped workflow graph.

    Same data as the wire ``WorkflowGraph`` but with three affordances an
    agent finds useful:
      * ``nodes`` are in topological order when the graph is a DAG (the
        common case) — reading top-to-bottom mirrors execution order,
      * ``edges`` carry ``source_label`` / ``target_label`` so a human or
        an LLM can read them without doing an id lookup,
      * ``topology_text`` renders a compact ``a[out] → b[in → out] → c[in]``
        chain that gives the agent an instant mental picture,
      * ``is_dag`` tells the agent up front whether the graph can even run.

    Humans on the canvas never see these extra fields — they're additive.
    """

    recipe_dependencies: list[dict[str, Any]] = Field(default_factory=list)
    variables: dict[str, dict[str, Any]] = Field(default_factory=dict)
    variable_values: dict[str, Any] = Field(default_factory=dict)
    pinned_params: dict[str, list[str]] = Field(default_factory=dict)
    case_preview_nodes: dict[Literal["input", "output"], str] = Field(default_factory=dict)
    nodes: list[GraphNodeOut]
    edges: list[GraphEdgeOut]
    is_dag: bool = Field(description="False if the graph has a cycle — cannot be run.")
    topology_text: str = Field(
        description=(
            "Compact human/agent-readable rendering of the DAG. One line per "
            "'edge chain'. Empty when the graph has no edges or no nodes."
        )
    )


class WorkflowLastRun(BaseModel):
    snapshot_id: str
    created_ts: float
    state: str
    state_counts: dict[str, int] = Field(default_factory=dict)
    job_count: int


class WorkflowSummary(BaseModel):
    id: str | None = None
    path: str | None = None
    missing: bool = False
    workflow_id: str
    name: str
    node_count: int
    created_ts: float
    updated_ts: float
    last_run: WorkflowLastRun | None = None


class WorkflowDetail(BaseModel):
    id: str | None = None
    path: str | None = None
    missing: bool = False
    mtime: float | None = None
    rev: int = 0
    saving: bool = False
    recipe_issues: list[dict[str, Any]] = Field(default_factory=list)
    workflow_id: str
    name: str
    graph: WorkflowGraphOut
    created_ts: float
    updated_ts: float


class WorkflowSaveResult(BaseModel):
    workflow_id: str
    name: str
    updated_ts: float


class WorkflowDeleteResult(BaseModel):
    workflow_id: str
    state: str = Field(examples=["deleted"])


class WorkflowRunResult(BaseModel):
    workflow_id: str
    snapshot_id: str
    node_count: int


class RunSummary(BaseModel):
    """One row in ``GET /api/workflows/{id}/runs``."""

    snapshot_id: str
    workflow_id: str
    case_id: str | None = None
    version_id: str | None = None
    parent_snapshot_id: str | None = None
    target_node_id: str | None = None
    attempt_state: str | None = None
    created_ts: float
    node_count: int
    job_count: int
    state_counts: dict[str, int] = Field(default_factory=dict)
    state: str = Field(description="Rollup: done | failed | running | pending | cancelled")
    # DB-cheap artifact rollup: ``{total, deleted}``. ``total`` counts
    # every handle any of this snapshot's jobs produced; ``deleted``
    # counts how many the user has cleaned via the Artifacts page.
    # Filesystem-alive / dead / incomplete require the opt-in
    # ``?check=1`` on GET /api/artifacts — this endpoint stays cheap.
    artifact_counts: dict[str, int] = Field(default_factory=dict)
    # V12 user annotations. Defaults make old clients / partially-migrated
    # DBs safe: favorite=false, note absent.
    favorite: bool = False
    note: str | None = None


class ArtifactRow(BaseModel):
    """One row in ``GET /api/artifacts``.

    Everything the Artifacts page needs to render one line plus the
    optional filesystem-liveness bucket populated by ``?check=1``.
    ``state`` is the frontend-facing classification; without ``?check=1``
    it's just ``"deleted"`` for rows with a non-null ``deleted_ts`` and
    ``"unknown"`` otherwise (the FS truth wasn't asked for).
    """

    handle_id: str
    node_id: str
    job_id: str | None = None
    workflow_id: str | None = None
    algorithm_name: str | None = None
    algorithm_version: str | None = None
    storage: str = "dir"  # "dir" | "file"
    tags: list[str] = Field(default_factory=list)
    output_port_name: str | None = None
    path: str = ""
    size_bytes: int | None = None  # value recorded at register-time
    created_ts: float
    deleted_ts: float | None = None
    # Populated by ``?check=1``: "alive" | "incomplete" | "dead" |
    # "deleted" | "unknown".
    state: str = "unknown"
    # Freshly observed size / mtime from the FS check (dirs report only
    # mtime because dir size requires walking).
    live_size_bytes: int | None = None
    live_mtime: float | None = None


class ArtifactDeleteResponse(BaseModel):
    """Response body for ``DELETE /api/artifacts/{handle_id}``."""

    handle_id: str
    ok: bool
    freed_bytes: int | None = None
    error: str | None = None


class SnapshotJobOut(BaseModel):
    job_id: str
    workflow_id: str
    node_id: str | None = None
    graph_node_id: str | None = None
    algorithm_name: str
    algorithm_version: str
    state: str
    progress: Progress | None = None
    fail_reason: str | None = None
    fail_exit_code: int | None = None
    fail_message: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    input_handles: dict[str, str] = Field(default_factory=dict)
    output_handles: dict[str, str] | None = None
    # Per-output-port liveness marker, DB-cheap. ``deleted`` = the row
    # was tombstoned by the Artifacts page; ``pending`` = FS truth not
    # (yet) checked. The frontend renders a small badge from this so
    # snapshot inspection makes it obvious when a preview will 404. Live
    # ``alive`` / ``incomplete`` / ``dead`` states come from
    # ``GET /api/artifacts?check=1`` — the snapshot endpoint stays cheap.
    output_handle_states: dict[str, str] = Field(default_factory=dict)
    reused_from_job_id: str | None = Field(
        default=None,
        description=(
            "Set on rerun-from-node reused rows. Points at the original "
            "job whose output handles this row inherits. NULL for jobs "
            "that were dispatched normally."
        ),
    )
    started_ts: float | None = None
    parent_job_id: str | None = None
    shard_element_id: str | None = None
    # Batched shards (Candidate A). See :class:`hololab.gateway.jobs.Job`
    # for the invariant. ``shard_element_id`` is still populated (=
    # first element) so pre-batch frontends keep rendering; new
    # frontends read this list to compute "elements 47/100" progress.
    shard_element_ids: list[str] | None = None
    expected_shards: int | None = None
    created_ts: float
    updated_ts: float


class CaseInheritedNode(BaseModel):
    graph_node_id: str
    job_id: str
    source_snapshot_id: str
    source_version_id: str
    origin_snapshot_id: str
    origin_version_id: str
    witness_sha256: str


class SnapshotCaseEvidence(BaseModel):
    attempt_id: str
    version_id: str
    batch_id: str
    revision: str
    mode: str = "full"
    target_node_id: str | None = None
    inherited_nodes: list[CaseInheritedNode] = Field(default_factory=list)
    pinned_upstream_identities: dict[str, Any] | None = None
    reanchor_sources: list[dict[str, Any]] | None = None


class SnapshotDetail(BaseModel):
    result_adoption: dict[str, Any] | None = None
    historical_input_reference: dict[str, Any] | None = None
    variable_evidence: dict[str, Any] | None = None
    conditional_routing: dict[str, Any] | None = None
    published_as: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    code_evidence: dict[str, Any] = Field(default_factory=dict)
    preparation_error: str | None = None
    """One run: frozen graph + every job attached to it."""

    snapshot_id: str
    parent_snapshot_id: str | None = None
    case_id: str | None = None
    case_evidence: SnapshotCaseEvidence | None = None
    workflow_id: str
    created_ts: float
    graph: WorkflowGraphOut
    jobs: list[SnapshotJobOut]
    # Populated on the agent-oriented ``?wait_for_state=`` long-poll path
    # so a caller can tell whether the wait succeeded or timed out.
    waited: bool = False
    wait_timed_out: bool = False
    snapshot_cosmetics_atomic: bool = False


class RestoreResult(BaseModel):
    workflow_id: str
    name: str
    restored_from_snapshot_id: str
    updated_ts: float


class SnapshotDeletionArtifactCounts(BaseModel):
    """Ref-counted artifact breakdown for a snapshot-delete preview."""

    exclusive_count: int = Field(
        description="Artifacts referenced ONLY by this snapshot — will be rm'd."
    )
    shared_count: int = Field(
        description="Artifacts still referenced by another snapshot — will be kept."
    )
    exclusive_bytes: int = Field(
        description="Sum of registered ``size_bytes`` for the exclusive set."
    )
    missing_count: int | None = Field(
        default=None,
        description=(
            "Storage roots in the exclusive set already gone from disk (removed "
            "outside HoloLab). Deleting the run only tombstones their records. "
            "Null when the producing node could not be asked (unknown)."
        ),
    )
    reclaimable_bytes: int | None = Field(
        default=None,
        description=(
            "``exclusive_bytes`` minus the registered size of missing storage. "
            "Null when liveness is unknown."
        ),
    )


class SnapshotDeletionJobCounts(BaseModel):
    exclusive_count: int = Field(
        description="Attributed jobs orphaned by the delete — their rows are purged."
    )
    shared_count: int = Field(description="Attributed jobs still referenced elsewhere — jobs kept.")


class SnapshotDeletionLiveJob(BaseModel):
    job_id: str
    state: str
    algorithm_name: str


class SnapshotDeletionPreview(BaseModel):
    """``GET /api/snapshots/{sid}/deletion-preview`` payload."""

    snapshot_id: str
    workflow_id: str
    job_count: int
    live_jobs: list[SnapshotDeletionLiveJob] = Field(
        default_factory=list,
        description=(
            "Non-terminal (pending/assigned/running) jobs attributed to this "
            "snapshot. When non-empty the DELETE endpoint returns 409."
        ),
    )
    blocked: bool = Field(description="True iff any ``live_jobs`` present.")
    artifacts: SnapshotDeletionArtifactCounts
    jobs: SnapshotDeletionJobCounts


class SnapshotDeleteResult(BaseModel):
    """``DELETE /api/snapshots/{sid}`` payload."""

    snapshot_id: str
    workflow_id: str | None = None
    state: str = Field(examples=["deleted", "gone"])
    jobs_removed: int = 0
    jobs_kept_shared: int = 0
    artifacts_removed_from_disk: int = 0
    artifacts_tombstoned_only: int = 0
    artifacts_kept_shared: int = 0
    freed_bytes: int = 0
    artifact_tombstone_notes: list[dict[str, str]] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Overview — the "one call, tell me what's happening" endpoint
# ---------------------------------------------------------------------------


class OverviewJobs(BaseModel):
    counts_by_state: dict[str, int] = Field(
        default_factory=dict,
        description="Recent jobs grouped by state (done/failed/running/...).",
    )
    recent: list[JobRow] = Field(
        default_factory=list,
        description="Newest N jobs across all workflows, newest first.",
    )


class OverviewWorkflows(BaseModel):
    total: int
    by_last_run_state: dict[str, int] = Field(
        default_factory=dict,
        description="Counts of workflows grouped by their most recent run's rollup state.",
    )


class OverviewResponse(BaseModel):
    """One-call answer to 'what's the system doing right now?'."""

    version: str
    ts: float
    nodes: list[NodeInfo]
    workflows: OverviewWorkflows
    jobs: OverviewJobs
