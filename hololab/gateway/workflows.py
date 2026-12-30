"""Workflow graph model, persistence, and validation.

See ``docs/workflow-schema.md`` for the schema and semantics. This module owns:

- ``WorkflowGraph`` — the pydantic model that both draft and snapshot JSON
  round-trip through.
- ``WorkflowStore`` — SQLite CRUD for drafts and snapshots.
- ``validate_snapshot`` — pre-run validation (assignment, edges, tags, DAG).
- ``topological_order`` — Kahn's algorithm, returns ordered node ids or raises.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import asdict, dataclass, field
from itertools import islice
from typing import Any, Literal

import aiosqlite
from anyio import to_thread
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_serializer,
    model_validator,
)

from hololab.constants import is_conditional, is_portal, is_portal_in, is_portal_out
from hololab.gateway.array_assemble import AssemblySlots, port_view
from hololab.gateway.handles import Handle
from hololab.gateway.port_type_ir import (
    Declaration,
    PortTypeIR,
    PortTypes,
    compatible,
    from_legacy,
    render_type,
    unknown_runtime,
    views_from_aggregate,
)
from hololab.logging import get_logger
from hololab.package_identity import alias_index, package_key, validate_graph_identities
from hololab.persistence.db import Database
from hololab.persistence.diagnostics import phase
from hololab.type_registry import type_read_batch

log = get_logger("gateway.workflows")

# ---------------------------------------------------------------------------
# Graph model
# ---------------------------------------------------------------------------


class ExtensionModel(BaseModel):
    """Keep opaque JSON extensions, including explicit nulls, on round-trip."""

    model_config = ConfigDict(extra="allow")

    @model_serializer(mode="wrap")
    def _serialize_extensions(self, handler, info):
        data = handler(self)
        self._preserve_null_extensions(data, info)
        return data

    def _preserve_null_extensions(self, data, info):
        for key, value in (self.model_extra or {}).items():
            if (
                value is None
                and (info.include is None or key in info.include)
                and (info.exclude is None or key not in info.exclude)
            ):
                data[key] = None


class GraphPosition(ExtensionModel):
    """Cosmetic canvas coordinate."""

    model_config = ConfigDict(extra="allow")
    x: float = 0.0
    y: float = 0.0


class VariableDeclaration(ExtensionModel):
    model_config = ConfigDict(extra="allow")
    type: Literal["path", "int", "float", "bool", "string", "code"]
    description: str = ""
    default: Any = None


class GraphNode(ExtensionModel):
    """One algorithm-pack instance on the blueprint.

    Fields are classified into two families:

    * **Structural** — anything that affects a job's execution or its
      data lineage identity: ``algorithm_name``, ``algorithm_version``,
      ``params``, ``assigned_node_id``, ``arrayed_toggle``,
      ``parallelism``, plus the edges named on the surrounding
      :class:`WorkflowGraph`. These are
      IMMUTABLE inside a snapshot; a re-run that changes any of them
      Forks the snapshot (V8 model).

    * **Cosmetic** — observer-only fields that don't participate in
      dispatch: ``position`` and ``preview_open``. These are MUTABLE
      inside a snapshot; the ``PATCH .../cosmetic`` endpoints update
      them in place without forking, and edits on the draft
      back-propagate to the workflow's most recent snapshot so
      switching to the "last run" view carries the state over.
    """

    model_config = ConfigDict(extra="allow")

    id: str
    # ``kind`` deliberately lives in the persisted graph instead of being a
    # frontend-only node type.  View and comment cards are graph residents,
    # never pack instances or execution units.  Old graphs predate the field
    # and are normalized to ``algorithm`` before validation.
    kind: Literal["algorithm", "view", "comment", "intrinsic"] = "algorithm"
    operation: (
        Literal[
            "array-assemble",
            "constant-float-array",
            "constant-vec3-array",
            "if",
            "portal-in",
            "portal-out",
        ]
        | None
    ) = None
    assembly: AssemblySlots | None = None
    algorithm_name: str | None = None
    algorithm_version: str | None = None
    code_identity: dict[str, Any] | None = None
    # Portable declaration evidence only. Runtime port_types remain read-only.
    # Dict retains future extension fields across older readers/machines.
    interface_snapshot: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _interface_snapshot_identity(self):
        evidence = self.interface_snapshot
        if evidence is None:
            return self
        if evidence.get("schemaVersion") != 1:
            raise ValueError("unsupported interface snapshot schema")
        raw = evidence.get("declaration_json")
        if not isinstance(raw, str) or hashlib.sha256(raw.encode()).hexdigest() != evidence.get(
            "sha256"
        ):
            raise ValueError("interface snapshot checksum mismatch")
        contract = json.loads(raw)
        if not isinstance(contract, dict) or package_key(
            contract.get("name"), contract.get("version")
        ) != package_key(self.algorithm_name, self.algorithm_version):
            raise ValueError("interface snapshot package identity mismatch")
        if (
            not isinstance(contract.get("arrayable"), bool)
            or not isinstance(contract.get("inputs"), dict)
            or not isinstance(contract.get("outputs"), dict)
        ):
            raise ValueError("incomplete interface snapshot")
        return self

    position: GraphPosition = Field(default_factory=GraphPosition)
    params: dict[str, Any] = Field(default_factory=dict)
    param_bindings: dict[str, str] = Field(default_factory=dict)
    local_params: list[str] = Field(default_factory=list)
    port_values: dict[str, Any] = Field(default_factory=dict)
    assigned_node_id: str | None = None
    device: str = Field(default="default", strict=True, min_length=1)

    @model_serializer(mode="wrap")
    def _serialize_device(self, handler, info):
        data = handler(self)
        self._preserve_null_extensions(data, info)
        from hololab.constants import is_conditional, is_constant, is_portal

        if (
            self.kind in ("view", "comment")
            or is_constant(self)
            or is_conditional(self)
            or is_portal(self)
        ):
            data.pop("device", None)
        return data

    # Read-only: computed on every GET by :func:`agent_graph_dict` from
    # the pack catalog. Declared here so an agent (or the frontend) can
    # POST the same graph JSON it just GET'd — the field is accepted on
    # input and dropped on serialize (``exclude=True``), so the on-disk
    # graph stays canonical and callers don't have to strip it manually.
    constant: dict[str, Any] | None = Field(default=None, exclude=True)
    conditional: dict[str, Any] | None = Field(default=None, exclude=True)
    portal: dict[str, Any] | None = Field(default=None, exclude=True)
    resolved_outputs: dict[str, Any] | None = Field(default=None, exclude=True)
    port_types: PortTypes | None = Field(default=None, exclude=True)
    # Read-only: computed on every GET by
    # :func:`latest_runs_for_workflow` / :func:`latest_runs_for_snapshot`.
    # Same round-trip guarantee as ``resolved_outputs``: accepted on
    # input, dropped on serialize, never persisted. See ``agent_graph_dict``.
    latest_run: dict[str, Any] | None = Field(default=None, exclude=True)
    # Structural — when the pack is ``arrayable``, turning this on marks
    # mapped input/output with one extra outer array at wire time. The
    # scheduler dispatches one invocation per outer element; invocation
    # arrays declared in the manifest stay intact. Default False keeps the pre-arrayed behavior for
    # every existing node. See docs/pack-spec.md#arrayed-and-arrayable.
    arrayed_toggle: bool = False
    # Structural — upper bound on the number of shards this node's fan-out
    # dispatches concurrently. Effective concurrency = min(parallelism,
    # node daemon's max_concurrent_jobs). Default 1 preserves the pre-pool
    # serial dispatch. Only meaningful when ``arrayed_toggle`` is True on
    # an ``arrayable`` pack. Framework-level knob — deliberately not in
    # ``params`` so it never collides with pack-authored parameter names.
    parallelism: int = Field(default=1, ge=1)
    # Legacy input only. Canvas batching was removed; never persist it again.
    batch_size: int = Field(default=1, ge=1, exclude=True)

    @field_validator("batch_size")
    @classmethod
    def ignore_legacy_batch_size(cls, value: int) -> int:
        if value > 1:
            log.warning("canvas batch_size removed; using one element per shard", batch_size=value)
        return 1

    # Cosmetic — the name of the output port whose preview drawer is
    # currently expanded, or ``None`` when the drawer is closed.
    # Nullable so old graph JSON blobs (produced before this field
    # existed) round-trip cleanly through pydantic.
    preview_open: str | None = None
    # Cosmetic — optional plain-text note rendered above the node card.
    # Never participates in dispatch, staleness, or Fork decisions.
    comment: str | None = None
    # View-only cosmetic data. ``view_type`` is intentionally explicit so
    # future non-artifact stickers do not require another schema migration.
    view_type: Literal["artifact-preview"] | None = None
    title: str | None = None

    @field_validator("comment")
    @classmethod
    def _normalize_comment(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            return None
        return value

    @model_validator(mode="before")
    @classmethod
    def _legacy_kind(cls, value: Any) -> Any:
        if isinstance(value, dict) and "kind" not in value:
            return {**value, "kind": "algorithm"}
        return value

    @model_validator(mode="after")
    def _kind_fields(self) -> GraphNode:
        from hololab.constants import is_conditional, is_constant, is_portal_in, is_portal_out
        from hololab.gateway.portals import (
            PORTAL_ALGORITHM_VERSION,
            PORTAL_ID_PARAM,
            PORTAL_IN_ALGORITHM_NAME,
            PORTAL_OUT_ALGORITHM_NAME,
            validate_portal_node_id,
        )

        if self.kind != "algorithm" and not is_conditional(self) and self.param_bindings:
            raise ValueError("only algorithm parameters support variable bindings")
        if is_portal_in(self):
            id_err = validate_portal_node_id(self.id)
            if id_err:
                raise ValueError(id_err)
            if (
                self.assembly is not None
                or self.arrayed_toggle
                or self.view_type is not None
                or self.assigned_node_id is not None
                or self.port_values
                or self.params
                or self.local_params
            ):
                raise ValueError(
                    "portal-in intrinsic cannot have params, assembly, fan-out, views, port_values, or device assignment"
                )
            if self.algorithm_name not in (
                None,
                PORTAL_IN_ALGORITHM_NAME,
            ) or self.algorithm_version not in (None, PORTAL_ALGORITHM_VERSION):
                raise ValueError("portal-in intrinsic identity is reserved")
            self.algorithm_name = PORTAL_IN_ALGORITHM_NAME
            self.algorithm_version = PORTAL_ALGORITHM_VERSION
            return self
        if is_portal_out(self):
            if (
                self.assembly is not None
                or self.arrayed_toggle
                or self.view_type is not None
                or self.assigned_node_id is not None
                or self.port_values
                or self.local_params
            ):
                raise ValueError(
                    "portal-out intrinsic cannot have assembly, fan-out, views, port_values, or device assignment"
                )
            unknown_params = set(self.params) - {PORTAL_ID_PARAM}
            if unknown_params:
                raise ValueError(
                    f"portal-out intrinsic only supports '{PORTAL_ID_PARAM}' parameter, got {sorted(unknown_params)}"
                )
            if (
                PORTAL_ID_PARAM in self.params
                and self.params[PORTAL_ID_PARAM] is not None
                and not isinstance(self.params[PORTAL_ID_PARAM], str)
            ):
                raise ValueError("portal-out portal_id must be a string")
            if self.algorithm_name not in (
                None,
                PORTAL_OUT_ALGORITHM_NAME,
            ) or self.algorithm_version not in (None, PORTAL_ALGORITHM_VERSION):
                raise ValueError("portal-out intrinsic identity is reserved")
            self.algorithm_name = PORTAL_OUT_ALGORITHM_NAME
            self.algorithm_version = PORTAL_ALGORITHM_VERSION
            return self
        if is_conditional(self):
            if (
                self.assembly is not None
                or self.arrayed_toggle
                or self.view_type is not None
                or self.assigned_node_id is not None
                or self.port_values
            ):
                raise ValueError(
                    "if intrinsic cannot have assembly, fan-out, views, port_values, or device assignment"
                )
            unknown_params = set(self.params) - {"condition"}
            if unknown_params:
                raise ValueError(
                    f"if intrinsic only supports 'condition' parameter, got {sorted(unknown_params)}"
                )
            if (
                "condition" in self.params
                and self.params["condition"] is not None
                and not isinstance(self.params["condition"], str)
            ):
                raise ValueError("if condition must be a string")
            unknown_bindings = set(self.param_bindings) - {"condition"}
            if unknown_bindings:
                raise ValueError(
                    f"if intrinsic only supports binding 'condition', got {sorted(unknown_bindings)}"
                )
            expected = "@builtin/if"
            if self.algorithm_name not in (None, expected) or self.algorithm_version not in (
                None,
                "1",
            ):
                raise ValueError("if intrinsic identity is reserved")
            self.algorithm_name, self.algorithm_version = expected, "1"
            return self
        if is_constant(self):
            if (
                self.assembly is not None
                or self.arrayed_toggle
                or self.view_type is not None
                or self.assigned_node_id is not None
            ):
                raise ValueError(
                    "constants cannot have assembly, fan-out, views or device assignment"
                )
            expected = "@builtin/" + self.operation
            if self.algorithm_name not in (None, expected) or self.algorithm_version not in (
                None,
                "1",
            ):
                raise ValueError("constant intrinsic identity is reserved")
            self.algorithm_name, self.algorithm_version = expected, "1"
            return self
        if self.kind == "intrinsic":
            if self.operation != "array-assemble" or self.assembly is None:
                raise ValueError("intrinsic requires array-assemble operation and assembly slots")
            if self.params or self.arrayed_toggle or self.view_type is not None:
                raise ValueError("array-assemble cannot have params, fan-out, or view_type")
            if self.algorithm_name not in (
                None,
                "@builtin/array-assemble",
            ) or self.algorithm_version not in (None, "1"):
                raise ValueError("intrinsic identity is reserved")
            self.algorithm_name = "@builtin/array-assemble"
            self.algorithm_version = "1"
            return self
        if self.operation is not None or self.assembly is not None:
            raise ValueError("only intrinsic nodes can declare assembly configuration")
        if self.kind == "algorithm":
            if not self.algorithm_name or not self.algorithm_version:
                raise ValueError("algorithm nodes require algorithm_name and algorithm_version")
            if self.view_type is not None:
                raise ValueError("algorithm nodes cannot declare view_type")
        elif self.kind == "comment":
            if self.algorithm_name is not None or self.algorithm_version is not None:
                raise ValueError("comment nodes cannot declare an algorithm")
            if self.view_type is not None:
                raise ValueError("comment nodes cannot declare view_type")
            if (
                self.assigned_node_id is not None
                or self.params
                or self.port_values
                or self.arrayed_toggle
                or self.local_params
            ):
                raise ValueError(
                    "comment nodes cannot have params, port_values, fan-out, local_params, or assigned_node_id"
                )
        else:
            if self.algorithm_name is not None or self.algorithm_version is not None:
                raise ValueError("view nodes cannot declare an algorithm")
            if self.view_type != "artifact-preview":
                raise ValueError("view nodes require view_type='artifact-preview'")
            if self.assigned_node_id is not None or self.params:
                raise ValueError("view nodes cannot have params or assigned_node_id")
        return self


NON_EXECUTING_NODE_KINDS = ("view", "comment")


def is_non_executing_node(node: GraphNode) -> bool:
    """True for canvas-only functional cards (view, comment) that never execute."""

    return node.kind in NON_EXECUTING_NODE_KINDS


def is_task_node(node: GraphNode) -> bool:
    from hololab.constants import is_conditional, is_constant, is_portal

    return (
        is_algorithm_node(node)
        and not is_constant(node)
        and not is_conditional(node)
        and not is_portal(node)
    )


def is_algorithm_node(node: GraphNode) -> bool:
    """Legacy predicate for executable residents: pack algorithms or intrinsics."""

    return node.kind in ("algorithm", "intrinsic")


class GraphEdge(ExtensionModel):
    """One data-dependency edge between two algorithm nodes' ports.

    ``source_label`` / ``target_label`` are denormalised outputs the GET
    endpoint injects so a human or agent can read the graph without
    resolving node ids by hand. They are accepted on input (so a caller
    can round-trip a GET response verbatim to POST) but excluded from
    the on-disk serialization — the graph on disk stays canonical, the
    labels are re-derived when we render the next GET.
    """

    model_config = ConfigDict(extra="allow")

    id: str
    source: str
    sourceHandle: str
    target: str
    targetHandle: str
    source_label: str | None = Field(default=None, exclude=True)
    target_label: str | None = Field(default=None, exclude=True)


class WorkflowGraph(ExtensionModel):
    """Complete graph — nodes + edges. Same shape for draft and snapshot.

    ``is_dag`` / ``topology_text`` mirror the denormalisation on ``GraphEdge``:
    computed lazily on GET, accepted but ignored on POST so a caller can
    take the GET body and PUT it back without hand-stripping fields.
    """

    model_config = ConfigDict(extra="allow")

    recipe_dependencies: list[dict[str, Any]] = Field(default_factory=list)
    variables: dict[str, VariableDeclaration] = Field(default_factory=dict)
    variable_values: dict[str, Any] = Field(default_factory=dict)
    execution: dict[str, Any] | None = None
    pinned_params: dict[str, list[str]] = Field(default_factory=dict)
    case_preview_nodes: dict[Literal["input", "output"], str] = Field(default_factory=dict)
    nodes: list[GraphNode] = Field(default_factory=list)
    edges: list[GraphEdge] = Field(default_factory=list)
    is_dag: bool | None = Field(default=None, exclude=True)
    topology_text: str | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def _unique_node_ids(self) -> WorkflowGraph:
        seen: set[str] = set()
        for node in self.nodes:
            if not node.id or not node.id.strip():
                raise ValueError("graph node id must not be empty")
            if node.id in seen:
                raise ValueError(f"duplicate graph node id: {node.id!r}")
            seen.add(node.id)
        return self


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def preserve_graph_extensions(previous: BaseModel, incoming: BaseModel):
    """Keep omitted extensions, matching graph residents by stable ID.

    Known editable fields still use replacement semantics (including removals
    from params/maps and deletion of nodes/edges). Omitted device and Case
    preview settings are preserved for older clients.
    """
    result = incoming.model_copy(deep=True)
    extras = copy.deepcopy(previous.model_extra or {})
    extras.update(result.model_extra or {})
    if result.model_config.get("extra") == "allow":
        object.__setattr__(result, "__pydantic_extra__", extras)
    for name in type(incoming).model_fields:
        old, new = getattr(previous, name), getattr(result, name)
        if name in ("device", "case_preview_nodes") and name not in incoming.model_fields_set:
            setattr(result, name, old)
        elif isinstance(old, BaseModel) and isinstance(new, BaseModel):
            setattr(result, name, preserve_graph_extensions(old, new))
        elif name in ("nodes", "edges"):
            by_id = {item.id: item for item in old}
            setattr(
                result,
                name,
                [
                    preserve_graph_extensions(by_id[item.id], item) if item.id in by_id else item
                    for item in new
                ],
            )
        elif name == "variables":
            setattr(
                result,
                name,
                {
                    key: preserve_graph_extensions(old[key], value) if key in old else value
                    for key, value in new.items()
                },
            )
    return result


@dataclass
class WorkflowRow:
    workflow_id: str
    name: str
    graph: WorkflowGraph
    created_ts: float
    updated_ts: float


class WorkflowConflict(Exception):
    """Raised by :meth:`WorkflowStore.save_draft` when ``base_updated_ts`` does
    not match the persisted row's ``updated_ts``.

    Concurrent-edit guard: a client that read the draft at ``updated_ts=A``
    must include ``base_updated_ts=A`` on save. If someone else (another tab,
    an agent, a curl command) has since bumped the row to ``updated_ts=B``,
    this exception fires with ``current`` carrying the fresh row so the
    endpoint can surface both versions and the client can decide.
    """

    def __init__(self, *, current: WorkflowRow, base_updated_ts: float) -> None:
        self.current = current
        self.base_updated_ts = base_updated_ts
        super().__init__(
            f"workflow {current.workflow_id!r} was modified concurrently "
            f"(client base_updated_ts={base_updated_ts}, current updated_ts={current.updated_ts})"
        )


class WorkflowPreconditionRequired(Exception):
    """Raised when an update to an existing draft omits ``base_updated_ts``.

    Layer-2 of the "stop stale-tab clobber" defence: legacy clients (older
    bundles, unaware scripts) used to slip through the optimistic-lock by
    simply not sending ``base_updated_ts``, so the fresh row got clobbered
    with 200-OK-and-a-warning. When ``require_base_updated_ts=True`` and
    the row already exists, save_draft refuses instead — the endpoint
    renders 428 Precondition Required so the client can pick up the
    version-aware code path (or the explicit ``overwrite`` opt-out).
    """

    def __init__(self, *, current: WorkflowRow) -> None:
        self.current = current
        super().__init__(
            f"workflow {current.workflow_id!r} exists but the save carried no "
            "base_updated_ts; include it (or opt into unconditional overwrite)"
        )


@dataclass
class SnapshotRow:
    snapshot_id: str
    workflow_id: str
    graph: WorkflowGraph
    created_ts: float
    # Populated when this snapshot was forked from another (Continue/Fork
    # model, V8+). None for snapshots produced by the classic "run whole
    # workflow" path or by the first dispatch on a workflow.
    parent_snapshot_id: str | None = None
    # V12 user annotations — safe defaults so callers never see None on old rows.
    favorite: bool = False
    note: str | None = None
    stored_graph_json: str | None = field(default=None, repr=False, compare=False)
    case_id: str | None = None


def draft_graph(graph: WorkflowGraph) -> WorkflowGraph:
    # Draft-only cleanup: a connected input has no stored inline backup.
    # Snapshot creation/replay deliberately keeps its historical semantics.
    inline_values = (graph.execution or {}).get("parameter_inline_values", {})
    # Strip execution before deep-copying so a 1 MB frozen execution payload is
    # never copied just to be discarded immediately below.
    graph = graph.model_copy(update={"execution": None}).model_copy(deep=True)
    for node in graph.nodes:
        if node.id in inline_values:
            for name in node.param_bindings:
                if name in inline_values[node.id]:
                    node.params[name] = copy.deepcopy(inline_values[node.id][name])
                else:
                    node.params.pop(name, None)
    by_id = {node.id: node for node in graph.nodes}
    for edge in graph.edges:
        if edge.target in by_id:
            by_id[edge.target].port_values.pop(edge.targetHandle, None)
    return graph


class WorkflowCaseTransfer(BaseModel):
    """An ordered workflow export carries Case identity and values without runs."""

    case_id: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=100)
    values: dict[str, Any]
    revision: int = Field(ge=0, strict=True)


class WorkflowStore:
    """CRUD for ``workflows`` (drafts) and ``snapshots``."""

    def __init__(self, db: Database, *, recipe_root=None, catalog=None) -> None:
        self._db = db
        self._snapshot_node_counts: dict[str, int] = {}
        self.case_write_lock = asyncio.Lock()
        self.file_authority = None
        self.workflow_files = None
        if recipe_root is not None:
            from hololab.gateway.file_authority import FileAuthority

            self.file_authority = FileAuthority(self, recipe_root, catalog or (lambda: []))

    async def save_draft(self, **kwargs) -> WorkflowRow:
        if kwargs.get("workflow_id"):
            previous = await self.get_draft(kwargs["workflow_id"])
            if previous:
                kwargs["graph"] = preserve_graph_extensions(previous.graph, kwargs["graph"])
        if self.file_authority:
            row = await self.file_authority.save(**kwargs)
        else:
            async with self.case_write_lock:
                row = await self._save_cached(**kwargs)
        if kwargs["graph"].variable_values or "variable_values" in kwargs["graph"].model_fields_set:
            from hololab.gateway.legacy_case_input import project_graph

            row.graph = await project_graph(self, row)
        return row

    async def get_draft(self, workflow_id: str) -> WorkflowRow | None:
        if self.workflow_files is not None:
            return await self.workflow_files.resolve(workflow_id)
        if self.file_authority:
            return await self.file_authority.get(workflow_id)
        return await self._get_cached(workflow_id)

    async def get_legacy_draft(self, workflow_id: str) -> WorkflowRow | None:
        from hololab.gateway.legacy_case_input import project_graph

        row = await self.get_draft(workflow_id)
        if row is not None:
            row.graph = await project_graph(self, row)
        return row

    # -- drafts --------------------------------------------------------------

    async def _save_cached(
        self,
        *,
        workflow_id: str | None,
        name: str,
        graph: WorkflowGraph,
        base_updated_ts: float | None = None,
        require_base_updated_ts: bool = False,
        preserve_updated_ts: bool = False,
        initial_cases: list[WorkflowCaseTransfer] | None = None,
        legacy_values_write: bool = True,
    ) -> WorkflowRow:
        """Upsert a workflow draft. Returns the persisted row.

        Optimistic-lock semantics:

        * ``base_updated_ts=None`` — legacy last-write-wins mode. Kept as
          the default so older clients (scripts, agents, curl one-liners)
          still work at the store level. When ``require_base_updated_ts``
          is True and the row already exists, this path raises
          :class:`WorkflowPreconditionRequired` instead — the endpoint
          uses that to render 428 for browser clients while still
          leaving an explicit ``overwrite`` bypass for the trusted
          restore-from-snapshot / rollback callers.
        * ``base_updated_ts=<ts>`` — save only if the row's persisted
          ``updated_ts`` matches. On mismatch, :class:`WorkflowConflict`
          fires with the current row attached, and the endpoint renders
          409 so the client can reconcile instead of silently clobbering
          the other tab / agent's edits.

        The check + write is atomic under a single ``self._db.write``
        because the DB serialises writers; the read-modify-write happens
        inside one transaction, so two racing saves can't both pass the
        base-check.
        """

        validate_graph_identities(graph)

        graph = draft_graph(graph)
        wid = workflow_id or str(uuid.uuid4())
        # A binding row is also the format marker, including an empty map.
        devices = {n.id: n.assigned_node_id for n in graph.nodes if not is_non_executing_node(n)}
        bindings = (
            {"_format": 2, "devices": devices}
            if graph.variables or graph.variable_values
            else devices
        )
        local_parameters = {
            n.id: {key: n.params[key] for key in n.local_params if key in n.params}
            for n in graph.nodes
            if n.local_params
        }
        if local_parameters:
            if bindings.get("_format") != 2:
                bindings = {
                    "_format": 2,
                    "devices": devices,
                }
            bindings["parameter_values"] = local_parameters
        stored = graph.model_dump(exclude_none=True)
        stored.pop("variable_values", None)
        for node in stored["nodes"]:
            node.pop("assigned_node_id", None)
            for key in node.get("local_params", []):
                node["params"].pop(key, None)
        graph_json = json.dumps(stored)
        now = time.time()
        conflict_row: WorkflowRow | None = None
        precondition_row: WorkflowRow | None = None

        async def _write(conn: aiosqlite.Connection) -> None:
            nonlocal conflict_row, precondition_row
            need_existing_check = base_updated_ts is not None or require_base_updated_ts
            if need_existing_check:
                async with conn.execute(
                    "SELECT updated_ts FROM workflows WHERE workflow_id=?", (wid,)
                ) as cur:
                    existing = await cur.fetchone()
                if existing is not None:
                    if base_updated_ts is None:
                        # 428 path: caller demanded the CAS but sent nothing
                        # to compare against, and a row exists → refuse.
                        precondition_row = await self._read_row(conn, wid)
                        return
                    if existing[0] != base_updated_ts:
                        # Read the full row while still inside the write txn
                        # so the client's 409 body carries a consistent snapshot.
                        conflict_row = await self._read_row(conn, wid)
                        return
            if preserve_updated_ts and not need_existing_check:
                async with conn.execute(
                    "SELECT updated_ts FROM workflows WHERE workflow_id=?", (wid,)
                ) as cur:
                    existing_row = await cur.fetchone()
                if existing_row is not None:
                    await conn.execute(
                        "UPDATE workflows SET name=?, draft_json=? WHERE workflow_id=?",
                        (name, graph_json, wid),
                    )
                else:
                    await conn.execute(
                        """
                        INSERT INTO workflows (workflow_id, name, draft_json, updated_ts, created_ts)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (wid, name, graph_json, now, now),
                    )
            else:
                await conn.execute(
                    """
                    INSERT INTO workflows (workflow_id, name, draft_json, updated_ts, created_ts)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(workflow_id) DO UPDATE SET
                        name=excluded.name,
                        draft_json=excluded.draft_json,
                        updated_ts=excluded.updated_ts
                    """,
                    (wid, name, graph_json, now, now),
                )
            await conn.execute(
                "INSERT INTO workflow_bindings VALUES (?, ?) ON CONFLICT(workflow_id) "
                "DO UPDATE SET bindings_json=excluded.bindings_json",
                (wid, json.dumps(bindings)),
            )
            if not await conn.execute_fetchall(
                "SELECT 1 FROM workflow_cases WHERE workflow_id=? LIMIT 1",
                (wid,),
            ):
                from hololab.gateway.legacy_case_input import values_by_key

                case_values = values_by_key(graph)
                seeds = initial_cases or [
                    WorkflowCaseTransfer(
                        case_id=str(uuid.uuid4()), name="Case 1", values=case_values, revision=0
                    )
                ]
                await conn.executemany(
                    "INSERT INTO workflow_cases (case_id, workflow_id, name, values_json, revision, position) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    [
                        (
                            case.case_id,
                            wid,
                            case.name,
                            json.dumps(case.values, allow_nan=False),
                            case.revision,
                            pos,
                        )
                        for pos, case in enumerate(seeds)
                    ],
                )
                if initial_cases is None and graph.variable_values:
                    await conn.execute(
                        "INSERT INTO workflow_graph_case_compat VALUES (?, ?, ?, 0)",
                        (wid, seeds[0].case_id, json.dumps(case_values, allow_nan=False)),
                    )
            elif legacy_values_write and (
                graph.variable_values or "variable_values" in graph.model_fields_set
            ):
                from hololab.gateway.legacy_case_input import write_graph_values

                await write_graph_values(conn, wid, graph)

        await self._db.write(_write)
        if precondition_row is not None:
            raise WorkflowPreconditionRequired(current=precondition_row)
        if conflict_row is not None:
            raise WorkflowConflict(
                current=conflict_row,
                base_updated_ts=base_updated_ts,  # type: ignore[arg-type]
            )
        if base_updated_ts is None and workflow_id is not None and not require_base_updated_ts:
            log.info(
                "workflow save without base_updated_ts",
                workflow_id=wid,
                note="concurrent-edit guard bypassed; migrate the client to send base_updated_ts",
            )
        row = await self._get_cached(wid)
        assert row is not None
        return row

    @staticmethod
    async def _read_row(conn: aiosqlite.Connection, workflow_id: str) -> WorkflowRow | None:
        rows = await conn.execute_fetchall(
            """
            SELECT w.workflow_id, w.name, w.draft_json, w.created_ts, w.updated_ts, b.bindings_json
            FROM workflows w LEFT JOIN workflow_bindings b USING (workflow_id)
            WHERE w.workflow_id=?
            """,
            (workflow_id,),
        )
        if not rows:
            return None
        row = rows[0]
        graph = WorkflowGraph.model_validate_json(row[2])
        if row[5] is not None:
            local = json.loads(row[5])
            devices = local.get("devices", {}) if local.get("_format") == 2 else local
            graph.variable_values = {}
            for node in graph.nodes:
                node.assigned_node_id = devices.get(node.id)
                if local.get("_format") == 2:
                    node.params.update(local.get("parameter_values", {}).get(node.id, {}))
        return WorkflowRow(
            workflow_id=row[0],
            name=row[1],
            graph=graph,
            created_ts=row[3],
            updated_ts=row[4],
        )

    @staticmethod
    async def _read_updated_ts(conn: aiosqlite.Connection, workflow_id: str) -> float | None:
        """Read only the CAS field used by dispatch-time snapshot writes.

        ``_read_row`` parses the whole draft graph and applies local bindings.
        Snapshot creation/extension only needs this scalar to reject a draft
        that changed during dispatch, so parsing the graph here was pure
        critical-path work on every Continue/Fork.
        """

        rows = await conn.execute_fetchall(
            "SELECT updated_ts FROM workflows WHERE workflow_id=?", (workflow_id,)
        )
        return rows[0][0] if rows else None

    async def _get_cached(self, workflow_id: str) -> WorkflowRow | None:
        async with self._db.read() as conn:
            return await self._read_row(conn, workflow_id)

    async def restore_legacy_bindings(self, workflow_id: str) -> None:
        """Explicit downgrade; atomically recombine current bindings, never an old backup."""

        async def write(conn):
            row = await self._read_row(conn, workflow_id)
            if row is None:
                raise ValueError("workflow not found")
            await conn.execute(
                "UPDATE workflows SET draft_json=?, updated_ts=? WHERE workflow_id=?",
                (row.graph.model_dump_json(exclude_none=True), time.time(), workflow_id),
            )
            await conn.execute("DELETE FROM workflow_bindings WHERE workflow_id=?", (workflow_id,))

        await self._db.write(write)

    # -- workflow-wide viewer state ---------------------------------------

    async def get_viewer_view(self, workflow_id: str) -> dict[str, Any] | None:
        """Return the workflow's shared camera view, if one was saved."""
        async with (
            self._db.read() as conn,
            conn.execute(
                "SELECT view_json FROM workflow_viewer_views WHERE workflow_id=?",
                (workflow_id,),
            ) as cur,
        ):
            row = await cur.fetchone()
        return json.loads(row[0]) if row is not None else None

    async def put_viewer_view(self, workflow_id: str, view: dict[str, Any] | None) -> float:
        """Last-write-wins shared view update; ``None`` resets to factory."""
        now = time.time()
        missing = False

        async def _write(conn: aiosqlite.Connection) -> None:
            nonlocal missing
            async with conn.execute(
                "SELECT 1 FROM workflows WHERE workflow_id=?", (workflow_id,)
            ) as cur:
                if await cur.fetchone() is None:
                    missing = True
                    return
            if view is None:
                await conn.execute(
                    "DELETE FROM workflow_viewer_views WHERE workflow_id=?", (workflow_id,)
                )
            else:
                await conn.execute(
                    """
                    INSERT INTO workflow_viewer_views(workflow_id, view_json, updated_ts)
                    VALUES (?, ?, ?)
                    ON CONFLICT(workflow_id) DO UPDATE SET
                        view_json=excluded.view_json, updated_ts=excluded.updated_ts
                    """,
                    (workflow_id, json.dumps(view, separators=(",", ":")), now),
                )

        await self._db.write(_write)
        if missing:
            raise KeyError(workflow_id)
        return now

    async def list_drafts(self) -> list[dict[str, Any]]:
        """Read metadata and node counts without transferring full draft graphs."""
        async with self._db.read() as conn:
            rows = await (
                await conn.execute("""
                SELECT workflow_id, name,
                    CASE WHEN json_valid(draft_json) THEN
                        CASE WHEN json_type(draft_json, '$.nodes')='array'
                            THEN json_array_length(draft_json, '$.nodes') ELSE 0 END
                        ELSE 0 END,
                    created_ts, updated_ts
                FROM workflows ORDER BY updated_ts DESC
            """)
            ).fetchall()
        return [
            dict(workflow_id=r[0], name=r[1], node_count=r[2], created_ts=r[3], updated_ts=r[4])
            for r in rows
        ]

    async def delete_draft(self, workflow_id: str) -> None:
        if self.file_authority:
            async with self.file_authority.lock:
                path = self.file_authority.path(workflow_id)
                if path.exists():
                    path.rename(path.with_name(f"recipe.deleted-{uuid.uuid4().hex}.json"))

                async def delete_file_record(conn):
                    await conn.execute(
                        "DELETE FROM workflow_recipe_files WHERE workflow_id=?", (workflow_id,)
                    )
                    await conn.execute(
                        "DELETE FROM workflow_recipe_intents WHERE workflow_id=?", (workflow_id,)
                    )

                await self._db.write(delete_file_record)

        async def _write(conn: aiosqlite.Connection) -> None:
            # File-backed drafts keep a DB cache for offline/missing-file
            # recovery.  An API delete is an explicit permanent deletion, so
            # it must remove that registry/cache pair as well; otherwise the
            # gallery's registry -> cache fallback resurrects a ghost card.
            await conn.execute("DELETE FROM workflow_files WHERE id=?", (workflow_id,))
            await conn.execute(
                "DELETE FROM workflow_recipe_files WHERE workflow_id=?", (workflow_id,)
            )
            await conn.execute(
                "DELETE FROM workflow_recipe_intents WHERE workflow_id=?", (workflow_id,)
            )
            await conn.execute("DELETE FROM workflows WHERE workflow_id=?", (workflow_id,))

        await self._db.write(_write)

    # -- snapshots -----------------------------------------------------------

    async def create_snapshot(
        self,
        *,
        workflow_id: str,
        graph: WorkflowGraph,
        parent_snapshot_id: str | None = None,
        catalog: list[dict[str, Any]] | None = None,
        adopted_members: dict[str, str] | None = None,
        expected_attempts: dict[str, str] | None = None,
        inherited_members: list[tuple[str, str]] | None = None,
        inherited_write_span: dict[str, float] | None = None,
        owns_prepared_graph: bool = False,
        check_fork_parent: Callable[[aiosqlite.Connection], Awaitable[None]] | None = None,
        case_attempt: tuple[str, str] | None = None,
        case_inheritance: list[tuple[str, str, str, str, str, str, str]] | None = None,
    ) -> SnapshotRow:
        """Create a new snapshot row.

        ``parent_snapshot_id`` is set only when this snapshot was
        produced by a Fork operation (V8 Continue/Fork model). Storing
        the parent id lets the UI display "S-prime forked from S" without
        walking every ``snapshot_jobs`` attribution.
        """

        if catalog is not None and graph.execution is None:
            from hololab.gateway.preparation import resolve_recipe

            graph = resolve_recipe(graph, catalog)
        if graph.execution is None and any(node.param_bindings for node in graph.nodes):
            raise ValueError("变量绑定必须先经统一解析器准备再创建快照")
        from hololab.inline_values import effective_inline

        if self.file_authority and (graph.execution or {}).get("draft_updated_ts") is not None:
            await self.get_draft(workflow_id)
        if not owns_prepared_graph or graph.execution is None:
            graph = await to_thread.run_sync(lambda: graph.model_copy(deep=True))
        input_bindings = (graph.execution or {}).get("inline_values", {})
        if graph.execution is None:
            packs = packs_by_key_from_catalog(catalog or [])
            for node in graph.nodes:
                pack = packs.get((node.algorithm_name, node.algorithm_version))
                if pack:
                    input_bindings[node.id] = effective_inline(node, graph, pack)
                    for port, (_, payload) in input_bindings[node.id].items():
                        node.port_values[port] = payload["value"]
        snapshot_id = str(uuid.uuid4())
        graph_json = await to_thread.run_sync(lambda: graph.model_dump_json(exclude_none=True))
        now = time.time()

        async def _write(conn: aiosqlite.Connection) -> None:
            from fastapi import HTTPException

            expected = (graph.execution or {}).get("draft_updated_ts")
            if expected is not None:
                current_updated_ts = await self._read_updated_ts(conn, workflow_id)
                if current_updated_ts is None or current_updated_ts != expected:
                    raise HTTPException(
                        status_code=409, detail="Draft changed before snapshot commit"
                    )
            if check_fork_parent is not None:
                await check_fork_parent(conn)
            if case_attempt and parent_snapshot_id:
                async with conn.execute(
                    "SELECT 1 FROM snapshots WHERE snapshot_id=? AND workflow_id=? AND case_id=?",
                    (parent_snapshot_id, workflow_id, case_attempt[1]),
                ) as cursor:
                    if not await cursor.fetchone():
                        raise HTTPException(
                            409, "Case run parent was removed or does not belong to this Case"
                        )
            await conn.execute(
                "INSERT INTO snapshots (snapshot_id, workflow_id, graph_json, "
                "created_ts, parent_snapshot_id, case_id) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    snapshot_id,
                    workflow_id,
                    graph_json,
                    now,
                    parent_snapshot_id,
                    case_attempt[1] if case_attempt else None,
                ),
            )
            if case_attempt:
                await conn.execute(
                    "UPDATE case_attempts SET snapshot_id=? WHERE attempt_id=?",
                    (snapshot_id, case_attempt[0]),
                )
            if (
                case_attempt is None
                and catalog is None
                and parent_snapshot_id
                and not input_bindings
            ):
                await conn.execute(
                    "INSERT INTO snapshot_input_values SELECT ?, graph_node_id, input_port, digest FROM snapshot_input_values WHERE snapshot_id=?",
                    (snapshot_id, parent_snapshot_id),
                )
            from hololab.constants import OPERATIONS, constant_value, is_constant

            values = []
            input_rows = []
            constant_rows = []
            for node_id, bindings in input_bindings.items():
                for port, (digest, value) in bindings.items():
                    values.append((digest, json.dumps(value)))
                    input_rows.append((snapshot_id, node_id, port, digest))
            for node in graph.nodes:
                if is_constant(node):
                    digest, value = constant_value(node.operation, node.params)
                    values.append((digest, json.dumps(value)))
                    constant_rows.append(
                        (snapshot_id, node.id, OPERATIONS[node.operation][2], digest)
                    )

            if values:
                await conn.executemany(
                    "INSERT OR IGNORE INTO constant_values VALUES (?, ?)", values
                )
            if input_rows:
                await conn.executemany(
                    "INSERT INTO snapshot_input_values VALUES (?, ?, ?, ?)", input_rows
                )
            if constant_rows:
                await conn.executemany(
                    "INSERT INTO snapshot_constants VALUES (?, ?, ?, ?)", constant_rows
                )
            from hololab.gateway.artifact_lifecycle import validate_value_references

            async with conn.execute(
                "SELECT digest FROM snapshot_value_bindings WHERE snapshot_id=?", (snapshot_id,)
            ) as cur:
                digests = [r[0] for r in await cur.fetchall()]
            # Runs in the same writer transaction as binding creation. A
            # pending cleanup cannot acquire a new literal reference via Fork.
            await validate_value_references(conn, digests)
            if inherited_members:
                from hololab.gateway.registry import SnapshotJobsStore

                started = time.monotonic()
                await SnapshotJobsStore.attribute_in_transaction(
                    conn, snapshot_id, inherited_members
                )
                if inherited_write_span is not None:
                    inherited_write_span["fork_members_in_transaction"] = time.monotonic() - started
            if case_inheritance:
                await conn.executemany(
                    "INSERT INTO case_inherited_nodes VALUES (?,?,?,?,?,?,?,?)",
                    [(snapshot_id, *entry) for entry in case_inheritance],
                )
            if adopted_members is not None:
                from hololab.gateway.registry import SnapshotJobsStore

                async with conn.execute(
                    "SELECT snapshot_id FROM snapshots WHERE workflow_id=? AND case_id IS NULL AND snapshot_id!=? ORDER BY created_ts DESC LIMIT 1",
                    (workflow_id, snapshot_id),
                ) as cur:
                    head = await cur.fetchone()
                if not head or head[0] != parent_snapshot_id:
                    raise HTTPException(409, "Run head changed")
                for nid, expected_job in (expected_attempts or {}).items():
                    async with conn.execute(
                        "SELECT job_id,state FROM jobs WHERE workflow_id=? AND graph_node_id=? "
                        "AND parent_job_id IS NULL AND NOT EXISTS "
                        "(SELECT 1 FROM snapshots s WHERE s.snapshot_id=jobs.snapshot_id "
                        "AND s.case_id IS NOT NULL) ORDER BY created_ts DESC,job_id DESC LIMIT 1",
                        (workflow_id, nid),
                    ) as cur:
                        attempt = await cur.fetchone()
                    if (
                        not attempt
                        or attempt[0] != expected_job
                        or attempt[1] not in ("done", "cancelled", "failed", "interrupted")
                    ):
                        raise HTTPException(409, "Latest attempt changed or active")
                    if attempt[1] == "done" and attempt[0] != adopted_members[nid]:
                        raise HTTPException(409, "A newer successful result already exists")
                await SnapshotJobsStore.attribute_in_transaction(
                    conn, snapshot_id, [(jid, nid) for nid, jid in adopted_members.items()]
                )

        await self._db.write(_write)
        if len(self._snapshot_node_counts) >= 4096:
            self._snapshot_node_counts.clear()
        self._snapshot_node_counts[snapshot_id] = len(graph.nodes)
        return SnapshotRow(
            snapshot_id=snapshot_id,
            workflow_id=workflow_id,
            graph=graph,
            created_ts=now,
            parent_snapshot_id=parent_snapshot_id,
            case_id=case_attempt[1] if case_attempt else None,
        )

    async def extend_snapshot(
        self, baseline: SnapshotRow, graph: WorkflowGraph, *, protected: set[str]
    ) -> None:
        """Commit a Continue's evidence and literal bindings together.

        Submission serialization covers selection through job attribution. The
        compare-and-swap also refuses stale graph/head/draft evidence here.
        """
        from fastapi import HTTPException

        from hololab.constants import OPERATIONS, constant_value, is_constant
        from hololab.gateway.artifact_lifecycle import validate_value_references

        sid = baseline.snapshot_id

        async def write(conn):
            async with conn.execute(
                "SELECT snapshot_id FROM snapshots WHERE workflow_id=? AND case_id IS NULL ORDER BY created_ts DESC LIMIT 1",
                (baseline.workflow_id,),
            ) as cur:
                head = await cur.fetchone()
            current_updated_ts = await self._read_updated_ts(conn, baseline.workflow_id)
            expected = (graph.execution or {}).get("draft_updated_ts")
            if (
                not head
                or head[0] != sid
                or (expected is not None and current_updated_ts != expected)
            ):
                raise HTTPException(409, "Run head or draft changed before Continue commit")
            async with conn.execute(
                "SELECT graph_json FROM snapshots WHERE snapshot_id=? AND NOT EXISTS "
                "(SELECT 1 FROM case_versions WHERE version_id=?)",
                (sid, sid),
            ) as cur:
                row = await cur.fetchone()
            # Cosmetic patches preserve raw fields and can change JSON
            # formatting or node-level cosmetic properties (position /
            # preview_open / comment). Compare semantic snapshot evidence when
            # the fast path differs, and retain any concurrent cosmetic patch
            # applied to the snapshot while this Continue was in flight.
            baseline_json = baseline.graph.model_dump_json(exclude_none=True)
            cosmetic_keys = ("position", "preview_open", "comment")

            def _without_node_cosmetics(doc: dict[str, Any]) -> dict[str, Any]:
                out = dict(doc)
                if isinstance(doc.get("nodes"), list):
                    out["nodes"] = [
                        {k: v for k, v in node.items() if k not in cosmetic_keys}
                        if isinstance(node, dict)
                        else node
                        for node in doc["nodes"]
                    ]
                return out

            live_doc: dict[str, Any] | None = None
            if not row:
                raise HTTPException(409, "Run evidence changed before Continue commit")
            if row[0] != baseline_json:
                live_doc = json.loads(row[0])
                baseline_doc = json.loads(baseline_json)
                if json.dumps(_without_node_cosmetics(live_doc), sort_keys=True) != json.dumps(
                    _without_node_cosmetics(baseline_doc), sort_keys=True
                ):
                    raise HTTPException(409, "Run evidence changed before Continue commit")
            to_write = graph
            if live_doc is not None and isinstance(live_doc.get("nodes"), list):
                live_cosmetics = {
                    node["id"]: {k: node[k] for k in cosmetic_keys if k in node}
                    for node in live_doc["nodes"]
                    if isinstance(node, dict) and isinstance(node.get("id"), str)
                }
                if live_cosmetics:
                    to_write = graph.model_copy(deep=True)
                    for node in to_write.nodes:
                        patched = live_cosmetics.get(node.id)
                        if not patched:
                            continue
                        if "position" in patched and isinstance(patched["position"], dict):
                            node.position = GraphPosition.model_validate(patched["position"])
                        if "preview_open" in patched:
                            node.preview_open = patched["preview_open"]
                        if "comment" in patched:
                            node.comment = patched["comment"]
            await conn.execute(
                "UPDATE snapshots SET graph_json=? WHERE snapshot_id=?",
                (to_write.model_dump_json(exclude_none=True), sid),
            )
            # Rebuild only unprotected literal slots, including removed nodes.
            for table in ("snapshot_input_values", "snapshot_constants"):
                async with conn.execute(
                    f"SELECT DISTINCT graph_node_id FROM {table} WHERE snapshot_id=?", (sid,)
                ) as cur:
                    ids = [r[0] for r in await cur.fetchall()]
                for nid in ids:
                    if nid not in protected:
                        await conn.execute(
                            f"DELETE FROM {table} WHERE snapshot_id=? AND graph_node_id=?",
                            (sid, nid),
                        )
            for nid, bindings in (graph.execution or {}).get("inline_values", {}).items():
                if nid in protected:
                    continue
                for port, (digest, value) in bindings.items():
                    await conn.execute(
                        "INSERT OR IGNORE INTO constant_values VALUES (?, ?)",
                        (digest, json.dumps(value)),
                    )
                    await conn.execute(
                        "INSERT INTO snapshot_input_values VALUES (?, ?, ?, ?)",
                        (sid, nid, port, digest),
                    )
            for node in graph.nodes:
                if is_constant(node) and node.id not in protected:
                    digest, value = constant_value(node.operation, node.params)
                    await conn.execute(
                        "INSERT OR IGNORE INTO constant_values VALUES (?, ?)",
                        (digest, json.dumps(value)),
                    )
                    await conn.execute(
                        "INSERT INTO snapshot_constants VALUES (?, ?, ?, ?)",
                        (sid, node.id, OPERATIONS[node.operation][2], digest),
                    )
            async with conn.execute(
                "SELECT digest FROM snapshot_value_bindings WHERE snapshot_id=?", (sid,)
            ) as cur:
                await validate_value_references(conn, [r[0] for r in await cur.fetchall()])

        await self._db.write(write)

    async def extend_case_snapshot(
        self,
        baseline: SnapshotRow,
        graph: WorkflowGraph,
        *,
        protected: set[str],
        workflow_id: str,
        case_id: str,
        attempt_id: str,
        version_id: str,
        target_node_id: str,
        check_inputs: Callable[[aiosqlite.Connection], Awaitable[None]] | None = None,
    ) -> SnapshotRow | None:
        """Atomically append an unrun downstream Case node onto ``baseline``.

        Mirrors pre-Cases ``extend_snapshot`` Continue semantics while preserving
        Case head isolation, attempt traceability, immutability of prior
        protected nodes, and cleanup fencing. Returns the updated ``SnapshotRow``
        on commit, or ``None`` if a concurrent change disqualifies in-place
        Continue (caller should then cleanly Fork via ``create_snapshot``).
        """
        from hololab.constants import OPERATIONS, constant_value, is_constant
        from hololab.gateway.artifact_lifecycle import (
            validate_snapshot_writable,
            validate_value_references,
        )

        sid = baseline.snapshot_id
        baseline_json = await to_thread.run_sync(
            lambda: baseline.graph.model_dump_json(exclude_none=True)
        )
        cosmetic_keys = ("position", "preview_open", "comment")

        def _without_node_cosmetics(doc: dict[str, Any]) -> dict[str, Any]:
            out = dict(doc)
            if isinstance(doc.get("nodes"), list):
                out["nodes"] = [
                    {k: v for k, v in node.items() if k not in cosmetic_keys}
                    if isinstance(node, dict)
                    else node
                    for node in doc["nodes"]
                ]
            return out

        committed_graph: WorkflowGraph | None = None

        async def write(conn: aiosqlite.Connection) -> bool:
            nonlocal committed_graph
            # Guard against deletion/cleanup claims and dead input handles first.
            await validate_snapshot_writable(conn, sid)
            if check_inputs is not None:
                await check_inputs(conn)

            # Only the Case's current head Run may be extended in place;
            # historical non-head Runs remain strictly immutable.
            async with conn.execute(
                "SELECT snapshot_id FROM snapshots WHERE workflow_id=? AND case_id=? "
                "ORDER BY created_ts DESC, rowid DESC LIMIT 1",
                (workflow_id, case_id),
            ) as cur:
                head = await cur.fetchone()
            if not head or head[0] != sid:
                return False

            async with conn.execute(
                "SELECT 1 FROM snapshot_preparation_errors WHERE snapshot_id=? LIMIT 1",
                (sid,),
            ) as cur:
                if await cur.fetchone() is not None:
                    return False

            async with conn.execute(
                "SELECT attempt_id, state, mode, version_id "
                "FROM case_attempts WHERE snapshot_id=? AND attempt_id!=?",
                (sid, attempt_id),
            ) as cur:
                prior_attempts = await cur.fetchall()
            if not prior_attempts:
                return False
            for _, p_state, p_mode, p_version in prior_attempts:
                if p_version != version_id or p_mode == "incremental":
                    return False
                if p_state != "done" and not (p_state == "pending" and p_mode == "sync"):
                    return False

            # Target slot must still be unrun and all existing jobs on the Run
            # must be cleanly done (no concurrent dispatch, failure, or rerun).
            async with conn.execute(
                """
                SELECT 1 FROM (
                    SELECT j.graph_node_id, j.state
                    FROM snapshot_jobs sj JOIN jobs j ON j.job_id = sj.job_id
                    WHERE sj.snapshot_id = ?
                    UNION ALL
                    SELECT j.graph_node_id, j.state
                    FROM jobs j
                    WHERE j.snapshot_id = ?
                )
                WHERE graph_node_id = ? OR state != 'done'
                LIMIT 1
                """,
                (sid, sid, target_node_id),
            ) as cur:
                if await cur.fetchone() is not None:
                    return False

            async with conn.execute(
                "SELECT graph_json FROM snapshots WHERE snapshot_id=? AND workflow_id=? AND case_id=?",
                (sid, workflow_id, case_id),
            ) as cur:
                row = await cur.fetchone()
            if not row:
                return False

            live_doc: dict[str, Any] | None = None
            if row[0] != baseline_json:
                live_doc = json.loads(row[0])
                baseline_doc = json.loads(baseline_json)
                if json.dumps(_without_node_cosmetics(live_doc), sort_keys=True) != json.dumps(
                    _without_node_cosmetics(baseline_doc), sort_keys=True
                ):
                    return False

            to_write = graph
            if live_doc is not None and isinstance(live_doc.get("nodes"), list):
                live_cosmetics = {
                    node["id"]: {k: node[k] for k in cosmetic_keys if k in node}
                    for node in live_doc["nodes"]
                    if isinstance(node, dict) and isinstance(node.get("id"), str)
                }
                if live_cosmetics:
                    to_write = graph.model_copy(deep=True)
                    for node in to_write.nodes:
                        patched = live_cosmetics.get(node.id)
                        if not patched:
                            continue
                        if "position" in patched and isinstance(patched["position"], dict):
                            node.position = GraphPosition.model_validate(patched["position"])
                        if "preview_open" in patched:
                            node.preview_open = patched["preview_open"]
                        if "comment" in patched:
                            node.comment = patched["comment"]

            await conn.execute(
                "UPDATE snapshots SET graph_json=? WHERE snapshot_id=?",
                (to_write.model_dump_json(exclude_none=True), sid),
            )
            for table in ("snapshot_input_values", "snapshot_constants"):
                async with conn.execute(
                    f"SELECT DISTINCT graph_node_id FROM {table} WHERE snapshot_id=?", (sid,)
                ) as cur:
                    ids = [r[0] for r in await cur.fetchall()]
                for nid in ids:
                    if nid not in protected:
                        await conn.execute(
                            f"DELETE FROM {table} WHERE snapshot_id=? AND graph_node_id=?",
                            (sid, nid),
                        )
            for nid, bindings in (graph.execution or {}).get("inline_values", {}).items():
                if nid in protected:
                    continue
                for port, (digest, value) in bindings.items():
                    await conn.execute(
                        "INSERT OR IGNORE INTO constant_values VALUES (?, ?)",
                        (digest, json.dumps(value)),
                    )
                    await conn.execute(
                        "INSERT OR IGNORE INTO snapshot_input_values VALUES (?, ?, ?, ?)",
                        (sid, nid, port, digest),
                    )
            for node in graph.nodes:
                if is_constant(node):
                    digest, value = constant_value(node.operation, node.params)
                    await conn.execute(
                        "INSERT OR IGNORE INTO constant_values VALUES (?, ?)",
                        (digest, json.dumps(value)),
                    )
                    await conn.execute(
                        "INSERT OR IGNORE INTO snapshot_constants VALUES (?, ?, ?, ?)",
                        (sid, node.id, OPERATIONS[node.operation][2], digest),
                    )
            async with conn.execute(
                "SELECT digest FROM snapshot_value_bindings WHERE snapshot_id=?", (sid,)
            ) as cur:
                await validate_value_references(conn, [r[0] for r in await cur.fetchall()])

            cur = await conn.execute(
                "UPDATE case_attempts SET snapshot_id=?, snapshot_published=1 "
                "WHERE attempt_id=? AND snapshot_id IS NULL",
                (sid, attempt_id),
            )
            if cur.rowcount != 1:
                return False

            committed_graph = to_write
            return True

        ok = await self._db.write(write)
        if not ok or committed_graph is None:
            return None
        self._snapshot_node_counts[sid] = len(committed_graph.nodes)
        return SnapshotRow(
            snapshot_id=sid,
            workflow_id=workflow_id,
            graph=committed_graph,
            created_ts=baseline.created_ts,
            parent_snapshot_id=baseline.parent_snapshot_id,
            case_id=case_id,
        )

    async def get_snapshot(
        self, snapshot_id: str, *, for_display: bool = False
    ) -> SnapshotRow | None:
        graph_column = "graph_json"
        if for_display:
            # Display only checks the first legacy Continue receipt when
            # resolving adoptions (see adoption_records). Project it in the
            # SQLite reader before Pydantic sees the frozen history. Execution
            # and rerun callers still receive the complete immutable graph.
            graph_column = """
                CASE WHEN json_type(graph_json, '$.execution.continuation_evidence') = 'array'
                THEN json_replace(graph_json, '$.execution.continuation_evidence',
                    CASE WHEN json_array_length(graph_json, '$.execution.continuation_evidence') >= 2
                          AND json_type(graph_json, '$.execution.continuation_evidence[0].inherited_adoptions') = 'object'
                    THEN json_array(json_object('inherited_adoptions',
                         json_extract(graph_json, '$.execution.continuation_evidence[0].inherited_adoptions')), NULL)
                    ELSE json_array() END)
                ELSE graph_json END
            """
        async with self._db.read() as conn:
            rows = await conn.execute_fetchall(
                f"SELECT snapshot_id, workflow_id, {graph_column}, created_ts, "
                "parent_snapshot_id, favorite, note, case_id FROM snapshots WHERE snapshot_id=?",
                (snapshot_id,),
            )
        if not rows:
            return None
        row = rows[0]
        graph = (
            await asyncio.to_thread(WorkflowGraph.model_validate_json, row[2])
            if len(row[2]) >= 64 * 1024
            else WorkflowGraph.model_validate_json(row[2])
        )
        return SnapshotRow(
            snapshot_id=row[0],
            workflow_id=row[1],
            graph=graph,
            created_ts=row[3],
            parent_snapshot_id=row[4],
            favorite=bool(row[5]) if row[5] is not None else False,
            note=row[6],
            stored_graph_json=None if for_display else row[2],
            case_id=row[7],
        )

    async def get_snapshot_preview_graph(self, snapshot_id: str) -> WorkflowGraph | None:
        """Read graph declarations for preview tags and axes without run evidence."""
        async with self._db.read() as conn:
            rows = await conn.execute_fetchall(
                "SELECT json_remove(graph_json, '$.execution') FROM snapshots WHERE snapshot_id=?",
                (snapshot_id,),
            )
        if not rows:
            return None
        graph_json = rows[0][0]
        if len(graph_json) >= 64 * 1024:
            return await asyncio.to_thread(WorkflowGraph.model_validate_json, graph_json)
        return WorkflowGraph.model_validate_json(graph_json)

    async def get_snapshots_for_selection(self, snapshot_ids: list[str]) -> dict[str, SnapshotRow]:
        """Read graphs for canvas result selection, which never returns frozen graphs.

        Only the first historical Continue receipt can authorize an adoption.
        Retain that receipt and its length guard, using the same projection as
        the deployed display-only reader. Snapshot restore, extension and CAS
        still read the complete serialized graph.
        """
        if not snapshot_ids:
            return {}
        async with (
            self._db.read() as conn,
            conn.execute(
                """
                SELECT snapshot_id, workflow_id,
                    CASE WHEN json_type(graph_json, '$.execution.continuation_evidence') = 'array'
                    THEN json_replace(graph_json, '$.execution.continuation_evidence',
                        CASE WHEN json_array_length(graph_json, '$.execution.continuation_evidence') >= 2
                              AND json_type(graph_json, '$.execution.continuation_evidence[0].inherited_adoptions') = 'object'
                        THEN json_array(json_object('inherited_adoptions',
                             json_extract(graph_json, '$.execution.continuation_evidence[0].inherited_adoptions')), NULL)
                        ELSE json_array() END)
                    ELSE graph_json END,
                    created_ts, parent_snapshot_id, favorite, note
                FROM snapshots WHERE snapshot_id IN (SELECT value FROM json_each(?))
                """,
                (json.dumps(snapshot_ids),),
            ) as cur,
        ):
            rows = await cur.fetchall()

        def decode():
            return {
                row[0]: SnapshotRow(
                    snapshot_id=row[0],
                    workflow_id=row[1],
                    graph=WorkflowGraph.model_validate_json(row[2]),
                    created_ts=row[3],
                    parent_snapshot_id=row[4],
                    favorite=bool(row[5]) if row[5] is not None else False,
                    note=row[6],
                )
                for row in rows
            }

        return await asyncio.to_thread(decode)

    async def list_snapshots_for_workflow(self, workflow_id: str) -> list[SnapshotRow]:
        """Every snapshot ever taken for one workflow, newest first.

        Powers ``GET /api/workflows/{id}/runs`` — the "history of runs"
        panel that lets the user see past parameters and clone them back
        into the draft.
        """

        async with (
            self._db.read() as conn,
            conn.execute(
                "SELECT snapshot_id, workflow_id, graph_json, created_ts, "
                "parent_snapshot_id, favorite, note FROM snapshots WHERE workflow_id=? AND case_id IS NULL "
                "ORDER BY created_ts DESC",
                (workflow_id,),
            ) as cur,
        ):
            rows = await cur.fetchall()
        return [
            SnapshotRow(
                snapshot_id=r[0],
                workflow_id=r[1],
                graph=WorkflowGraph.model_validate_json(r[2]),
                created_ts=r[3],
                parent_snapshot_id=r[4],
                favorite=bool(r[5]) if r[5] is not None else False,
                note=r[6],
            )
            for r in rows
        ]

    async def patch_snapshot_annotations(
        self,
        snapshot_id: str,
        workflow_id: str,
        *,
        favorite: bool | None = None,
        note: str | None = None,
        clear_note: bool = False,
    ) -> bool:
        """Update favorite / note on a snapshot. Returns False if not found."""

        set_clauses: list[str] = []
        params: list[Any] = []

        if favorite is not None:
            set_clauses.append("favorite = ?")
            params.append(1 if favorite else 0)

        if clear_note:
            set_clauses.append("note = ?")
            params.append(None)
        elif note is not None:
            set_clauses.append("note = ?")
            params.append(note)

        if not set_clauses:
            # Nothing to write — verify the row exists.
            snap = await self.get_snapshot(snapshot_id)
            return snap is not None and snap.workflow_id == workflow_id

        params.extend([snapshot_id, workflow_id])

        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                f"UPDATE snapshots SET {', '.join(set_clauses)} "
                "WHERE snapshot_id=? AND workflow_id=?",
                params,
            )

        await self._db.write(_write)
        snap = await self.get_snapshot(snapshot_id)
        return snap is not None


# ---------------------------------------------------------------------------
# Graph algorithms
# ---------------------------------------------------------------------------


class GraphCycle(RuntimeError):
    """The graph contains a cycle — cannot topologically order."""


def topological_order(graph: WorkflowGraph) -> list[str]:
    """Return node ids in a valid execution order. Raises ``GraphCycle``.

    Uses Kahn's algorithm. Deterministic tie-breaking by node id keeps the
    order reproducible across runs on the same snapshot.
    """

    from hololab.gateway.portals import portal_virtual_links

    node_ids = [n.id for n in graph.nodes]
    incoming: dict[str, set[str]] = {nid: set() for nid in node_ids}
    outgoing: dict[str, set[str]] = defaultdict(set)

    for e in graph.edges:
        if e.source in incoming and e.target in incoming:
            incoming[e.target].add(e.source)
            outgoing[e.source].add(e.target)
    for src_id, dst_id in portal_virtual_links(graph):
        if src_id in incoming and dst_id in incoming:
            incoming[dst_id].add(src_id)
            outgoing[src_id].add(dst_id)

    ready: deque[str] = deque(sorted(nid for nid, ins in incoming.items() if not ins))
    ordered: list[str] = []
    while ready:
        nid = ready.popleft()
        ordered.append(nid)
        for downstream in sorted(outgoing[nid]):
            incoming[downstream].discard(nid)
            if not incoming[downstream]:
                ready.append(downstream)

    if len(ordered) != len(node_ids):
        raise GraphCycle(f"graph has a cycle; processed {len(ordered)}/{len(node_ids)} nodes")
    return ordered


def execution_topological_order(graph: WorkflowGraph) -> list[str]:
    """Topological order of executable nodes only.

    View edges describe observation, not data dependency.  Keeping this
    separate from :func:`topological_order` means canvas validation still
    catches malformed cycles while a sticker can never create a Job.
    Conditional (``if``) nodes are kept while sorting so transitive data
    dependencies through them are preserved, then omitted from the returned
    task list because they execute as zero-copy routing rather than Jobs.
    """

    algorithms = {n.id for n in graph.nodes if is_task_node(n)}
    routed_nodes = {
        n.id for n in graph.nodes if is_task_node(n) or is_conditional(n) or is_portal(n)
    }
    execution_graph = WorkflowGraph(
        nodes=[n for n in graph.nodes if n.id in routed_nodes],
        edges=[e for e in graph.edges if e.source in routed_nodes and e.target in routed_nodes],
    )
    return [nid for nid in topological_order(execution_graph) if nid in algorithms]


# ---------------------------------------------------------------------------
# Snapshot validation (pre-run)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InputPortView:
    """Minimal input-port view for snapshot validation."""

    tags: tuple[str, ...]
    required: bool
    arrayed: bool
    scalar: bool = False
    dim_labels: tuple[str, ...] = ()
    content_dims_from: str | None = None
    require_axis_label_match: bool = True
    inline: bool | None = None
    inline_default: Any = None
    storage: str = "dir"
    any_of: tuple[tuple[tuple[str, ...], bool, tuple[str, ...]], ...] = ()


@dataclass(frozen=True)
class OutputPortView:
    """Minimal output-port view for snapshot validation."""

    tags: tuple[str, ...]
    arrayed: bool
    # Name of an input port on the same pack whose (effective) tags this
    # output mirrors. None → this port's declared ``tags`` are authoritative.
    tags_from: str | None = None
    scalar: bool = False
    dim_labels: tuple[str, ...] = ()
    # Names a params key whose runtime value (list[str]) overrides
    # ``dim_labels`` at display time (e.g. ``regroup.out`` → ``output_dims``).
    dim_labels_from: str | None = None
    # Names an INPUT port on the same pack whose effective dim_labels
    # this output inherits (minus ``dim_labels_drop_outer`` outer layers).
    # See :class:`OutputSpec` for semantics.
    dim_labels_from_input: str | None = None
    dim_labels_drop_outer: int = 0


@dataclass(frozen=True)
class PackHandle:
    """Minimal pack view for snapshot validation.

    Ports are identified by their tag set (the "object type") plus an
    ``arrayed`` cardinality flag. Storage form (dir/file) is irrelevant
    to compatibility. ``arrayable`` says the pack's exec is data-parallel
    over arrayed inputs (see :class:`GraphNode.arrayed_toggle`).
    """

    inputs: dict[str, InputPortView]
    outputs: dict[str, OutputPortView]
    arrayable: bool = False
    param_defaults: dict[str, Any] = field(default_factory=dict)


@dataclass
class ValidationIssue:
    """One reason a snapshot is not runnable."""

    where: str  # "node:<id>" | "edge:<id>" | "graph"
    message: str


ANY_TAG = "any"


def tags_compatible(a: list[str], b: list[str]) -> bool:
    """Two tag sets are compatible iff they share at least one tag OR
    either side declares the ``any`` wildcard tag.

    Kept as a public helper for callers that already computed effective
    tag sets and want a pure set-overlap check. Snapshot validation uses
    :func:`ports_compatible` which additionally checks arrayed cardinality.

    Removed image aliases are rejected even against the ``any`` wildcard.
    """

    from hololab.manifest.data_contract import retired_tags

    if retired_tags().intersection(a) or retired_tags().intersection(b):
        return False
    if ANY_TAG in a or ANY_TAG in b:
        return True
    return bool(set(a) & set(b))


def ports_compatible(
    src_tags: list[str],
    src_arrayed: bool,
    tgt_tags: list[str],
    tgt_arrayed: bool,
    tgt_scalar: bool = False,
    src_dim_labels: list[str] | None = None,
    tgt_dim_labels: list[str] | None = None,
    require_axis_label_match: bool = True,
) -> bool:
    """Match tags and explicit collection structure; broadcast does not erase it.

    Unnamed axes are wildcard labels, not wildcard depth. A bare ``any`` may
    represent a generic structured value; removed image type names never match.
    """

    # Preserve the legacy optional-label API: if either side omits labels,
    # only cardinality and tags were requested. All graph callers supply
    # normalized axes through resolved_port_types instead.
    check_axes = src_dim_labels is not None and tgt_dim_labels is not None
    return compatible(
        from_legacy(src_tags, src_arrayed, src_dim_labels if check_axes else []),
        from_legacy(tgt_tags, tgt_arrayed, tgt_dim_labels if check_axes else []),
        tags_compatible,
        broadcast=tgt_scalar and src_arrayed and not tgt_arrayed,
        require_axis_label_match=require_axis_label_match,
    )


def effective_port_arrayed(
    port_arrayed: bool,
    pack_arrayable: bool,
    node_toggle: bool,
    port_scalar: bool = False,
    *,
    is_output: bool = False,
) -> bool:
    """Whether the effective value contains a collection.

    The manifest describes one invocation. Fan-out adds one outer collection
    to mapped inputs and every output; scalar inputs broadcast their full
    declared value unchanged. Depth is resolved separately, never with OR.
    """
    return port_arrayed or (pack_arrayable and node_toggle and (is_output or not port_scalar))


def effective_output_tags(
    node: GraphNode,
    pack: PackHandle,
    port_name: str,
    graph: WorkflowGraph,
    node_by_id: dict[str, GraphNode],
    packs_by_key: dict[tuple[str, str], PackHandle],
    _visited: set[tuple[str, str]] | None = None,
) -> list[str]:
    """Resolve an output port's effective tag set, following ``tags_from``.

    Generic utility packs (``arrayfy`` / ``get-index``) declare an output
    with ``tags_from: <input_port_name>`` so the element type propagates
    from whatever the caller wired into that input. At validation time
    we walk the wire back to the ultimate producer and adopt its effective
    output tags. A port without ``tags_from`` returns its declared tags
    verbatim (the original set-intersection semantics).

    Cycles collapse to ``["any"]`` — the graph should be a DAG by the
    time this runs, but propagation cycles (illegal manifest referencing
    itself, etc.) are still guarded so the check never loops.
    """

    if node.kind == "intrinsic" and node.operation == "array-assemble":
        from hololab.gateway.array_assemble import legacy, resolve

        return legacy(resolve(node, graph, node_by_id, packs_by_key))["tags"]
    if node.kind == "intrinsic" and node.operation == "if":
        from hololab.gateway.conditional import resolve_if_port_types

        _, outs = resolve_if_port_types(node, graph, node_by_id, packs_by_key)
        return list(outs.get(port_name, {}).get("tags", []))
    if is_portal(node):
        from hololab.gateway.portals import resolve_portal_port_types

        _, outs = resolve_portal_port_types(node, graph, node_by_id, packs_by_key)
        return list(outs.get(port_name, {}).get("tags", []))

    visited: set[tuple[str, str]] = set() if _visited is None else _visited
    key = (node.id, port_name)
    if key in visited:
        return [ANY_TAG]
    visited.add(key)

    port = pack.outputs.get(port_name)
    if port is None:
        return []
    if not port.tags_from:
        return list(port.tags)

    upstream_input = port.tags_from
    for edge in graph.edges:
        if edge.target != node.id or edge.targetHandle != upstream_input:
            continue
        up = node_by_id.get(edge.source)
        if up is None:
            break
        up_pack = port_view(up, packs_by_key)
        if up_pack is None:
            break
        return effective_output_tags(
            up, up_pack, edge.sourceHandle, graph, node_by_id, packs_by_key, visited
        )

    # Nothing (yet) wired to the referenced input, or the wire broke —
    # fall back to the declared tags (typically ``[any]``, matching-anything).
    return list(port.tags)


def _invocation_output_dim_labels(
    node: GraphNode,
    pack: PackHandle,
    port_name: str,
    graph: WorkflowGraph,
    node_by_id: dict[str, GraphNode],
    packs_by_key: dict[tuple[str, str], PackHandle],
    _visited: set[tuple[str, str]] | None = None,
) -> list[str] | None:
    """Resolve an output port's runtime dim_labels, following declarations.

    Precedence, in order:
      * ``dim_labels_from`` (a params key on the same node) — read the
        node's ``params[<key>]`` list[str] and use it verbatim.
      * ``dim_labels_from_input`` (an input port on the same node) —
        walk the wire feeding that input, recurse to the upstream output,
        then drop ``dim_labels_drop_outer`` outer layers.
      * declared ``dim_labels`` on the port — used as-is.

    Returns ``None`` when the port's derivation source is present but
    unresolvable (missing wire, upstream not in the graph, cycle). That
    signals "don't display labels yet" rather than a fabricated shape —
    the frontend then leaves the dim brackets off until real handles
    land, matching the "no half-baked [?] chips" policy.

    Cycles collapse to ``None`` — the graph should be a DAG but propagation
    cycles (illegal manifest referencing itself, etc.) are still guarded.
    """

    visited: set[tuple[str, str]] = set() if _visited is None else _visited
    key = (node.id, port_name)
    if key in visited:
        return None
    visited.add(key)

    port = pack.outputs.get(port_name)
    if port is None:
        return None

    if port.dim_labels_from:
        raw = node.params.get(port.dim_labels_from)
        if isinstance(raw, list) and all(isinstance(x, str) and x for x in raw):
            return list(raw)
        return list(port.dim_labels)

    if port.dim_labels_from_input:
        upstream_input = port.dim_labels_from_input
        for edge in graph.edges:
            if edge.target != node.id or edge.targetHandle != upstream_input:
                continue
            up = node_by_id.get(edge.source)
            if up is None:
                return None
            up_pack = port_view(up, packs_by_key)
            if up_pack is None:
                return None
            upstream_labels = effective_output_dim_labels(
                up, up_pack, edge.sourceHandle, graph, node_by_id, packs_by_key, visited
            )
            if upstream_labels is None:
                return None
            drop = max(0, port.dim_labels_drop_outer)
            if drop >= len(upstream_labels):
                return []
            return list(upstream_labels[drop:])
        return None

    if port.arrayed and port.tags_from and not port.dim_labels:
        for edge in graph.edges:
            if edge.target != node.id or edge.targetHandle != port.tags_from:
                continue
            up = node_by_id.get(edge.source)
            up_pack = port_view(up, packs_by_key) if up else None
            if not up_pack:
                return None
            dims = effective_output_dim_labels(
                up, up_pack, edge.sourceHandle, graph, node_by_id, packs_by_key, visited
            )
            return None if dims is None else ["", *dims]
        return None
    return list(port.dim_labels)


def effective_output_dim_labels(
    node, pack, port_name, graph, node_by_id, packs_by_key, _visited=None
):
    if node.kind == "intrinsic" and node.operation == "array-assemble":
        from hololab.gateway.array_assemble import legacy, resolve

        return legacy(resolve(node, graph, node_by_id, packs_by_key))["dim_labels"]
    if node.kind == "intrinsic" and node.operation == "if":
        from hololab.gateway.conditional import resolve_if_port_types

        _, outs = resolve_if_port_types(node, graph, node_by_id, packs_by_key)
        return list(outs.get(port_name, {}).get("dim_labels", []))
    if is_portal(node):
        from hololab.gateway.portals import resolve_portal_port_types

        _, outs = resolve_portal_port_types(node, graph, node_by_id, packs_by_key)
        return list(outs.get(port_name, {}).get("dim_labels", []))
    visited = set() if _visited is None else set(_visited)
    key = (node.id, port_name)
    if key in visited:
        return None
    labels = _invocation_output_dim_labels(
        node, pack, port_name, graph, node_by_id, packs_by_key, visited
    )
    if labels is None:
        return None
    port = pack.outputs[port_name]
    # A declared but unnamed collection still has one dimension.
    if port.arrayed and not labels:
        labels = [""]
    if not (pack.arrayable and node.arrayed_toggle):
        return labels
    outer = ""
    for edge in graph.edges:
        if (
            edge.target != node.id
            or edge.targetHandle not in pack.inputs
            or pack.inputs[edge.targetHandle].scalar
        ):
            continue
        upstream = node_by_id.get(edge.source)
        upstream_pack = port_view(upstream, packs_by_key) if upstream else None
        if upstream_pack:
            dims = effective_output_dim_labels(
                upstream,
                upstream_pack,
                edge.sourceHandle,
                graph,
                node_by_id,
                packs_by_key,
                visited | {key},
            )
            if dims:
                outer = dims[0]
                break
    return [outer, *labels]


def pack_handle_from_declaration(entry: dict[str, Any]) -> PackHandle | None:
    """Build a read-only ``PackHandle`` from a manifest or interface declaration.

    Strictly fail-closed on any malformed field: never raises on corrupted
    declarations, never splits bare strings into character tuples, and rejects
    ports lacking a valid type declaration.
    """
    if not isinstance(entry, dict):
        return None

    def _str_list(val: Any, *, allow_none: bool = True) -> tuple[str, ...] | None:
        if val is None:
            return () if allow_none else None
        if not isinstance(val, list):
            return None
        if any(not isinstance(item, str) or not item for item in val):
            return None
        return tuple(val)

    def _opt_str(val: Any) -> tuple[bool, str | None]:
        if val is None:
            return True, None
        if isinstance(val, str) and val:
            return True, val
        return False, None

    def _bool_field(mapping: dict[str, Any], key: str, default: bool) -> bool | None:
        if key not in mapping or mapping[key] is None:
            return default
        val = mapping[key]
        return val if isinstance(val, bool) else None

    arrayable = _bool_field(entry, "arrayable", False)
    if arrayable is None:
        return None

    raw_params = entry.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        return None
    param_defaults: dict[str, Any] = {}
    for pname, spec in (raw_params or {}).items():
        if not isinstance(pname, str) or not pname or not isinstance(spec, dict):
            return None
        if "default" in spec:
            param_defaults[pname] = spec["default"]

    raw_inputs = entry.get("inputs")
    raw_outputs = entry.get("outputs")
    if raw_inputs is not None and not isinstance(raw_inputs, dict):
        return None
    if not isinstance(raw_outputs, dict):
        return None

    inputs: dict[str, InputPortView] = {}
    for n, i in (raw_inputs or {}).items():
        if not isinstance(n, str) or not n or not isinstance(i, dict):
            return None
        tags = _str_list(i.get("tags"))
        required = _bool_field(i, "required", True)
        arrayed = _bool_field(i, "arrayed", False)
        scalar = _bool_field(i, "scalar", False)
        require_axis_label_match = _bool_field(i, "require_axis_label_match", True)
        inline = i.get("inline")
        storage = "dir" if i.get("storage") is None else i.get("storage")
        dim_labels = _str_list(i.get("dim_labels"))
        ok_cdf, content_dims_from = _opt_str(i.get("content_dims_from"))
        if (
            tags is None
            or required is None
            or arrayed is None
            or scalar is None
            or require_axis_label_match is None
            or (inline is not None and not isinstance(inline, bool))
            or storage not in ("dir", "file")
            or dim_labels is None
            or not ok_cdf
        ):
            return None
        raw_any_of = i.get("any_of")
        any_of_list: list[tuple[tuple[str, ...], bool, tuple[str, ...]]] = []
        if raw_any_of is not None:
            if not isinstance(raw_any_of, list):
                return None
            for v in raw_any_of:
                if not isinstance(v, dict):
                    return None
                v_tags = _str_list(v.get("tags"), allow_none=False)
                v_arrayed = _bool_field(v, "arrayed", False)
                v_dims = _str_list(v.get("dim_labels"))
                if not v_tags or v_arrayed is None or v_dims is None:
                    return None
                any_of_list.append((v_tags, v_arrayed, v_dims))
        if any_of_list:
            if tags or arrayed or dim_labels or scalar:
                return None
        elif not tags:
            return None
        inputs[n] = InputPortView(
            tags=tags,
            required=required,
            inline=inline,
            inline_default=i.get("inline_default"),
            storage=storage,
            arrayed=arrayed,
            scalar=scalar,
            dim_labels=dim_labels,
            content_dims_from=content_dims_from,
            require_axis_label_match=require_axis_label_match,
            any_of=tuple(any_of_list),
        )

    outputs: dict[str, OutputPortView] = {}
    for n, o in raw_outputs.items():
        if not isinstance(n, str) or not n or not isinstance(o, dict):
            return None
        tags = _str_list(o.get("tags"))
        arrayed = _bool_field(o, "arrayed", False)
        scalar = _bool_field(o, "scalar", False)
        dim_labels = _str_list(o.get("dim_labels"))
        ok_tf, tags_from = _opt_str(o.get("tags_from"))
        ok_dlf, dim_labels_from = _opt_str(o.get("dim_labels_from"))
        ok_dlfi, dim_labels_from_input = _opt_str(o.get("dim_labels_from_input"))
        raw_drop = o.get("dim_labels_drop_outer")
        if raw_drop is None:
            drop_outer = 0
        elif type(raw_drop) is int and raw_drop >= 0:
            drop_outer = raw_drop
        else:
            return None
        if (
            tags is None
            or arrayed is None
            or scalar is None
            or dim_labels is None
            or not ok_tf
            or not ok_dlf
            or not ok_dlfi
        ):
            return None
        if not tags and not tags_from:
            return None
        if tags_from is not None and tags_from not in inputs:
            return None
        outputs[n] = OutputPortView(
            tags=tags,
            arrayed=arrayed,
            tags_from=tags_from,
            scalar=scalar,
            dim_labels=dim_labels,
            dim_labels_from=dim_labels_from,
            dim_labels_from_input=dim_labels_from_input,
            dim_labels_drop_outer=drop_outer,
        )

    return PackHandle(
        inputs=inputs,
        outputs=outputs,
        arrayable=arrayable,
        param_defaults=param_defaults,
    )


class _NodeScopedPackIndex(dict):
    """Read-only pack view overlaying verified per-node historical declarations.

    Standard ``get((name, version))`` / ``__contains__`` / iteration ONLY expose
    live/frozen installed catalog entries. Per-node historical declarations are
    strictly opt-in via ``get_for_node(node)`` (never matching other nodes of the
    same package version and never matching ``excluded_node_id``), while
    ``blocked_node_ids`` suppresses fallback to drifted or untrusted live packs.
    """

    def __init__(
        self,
        base: dict[tuple[str, str], PackHandle],
        node_packs: dict[str, PackHandle],
        *,
        excluded_node_id: str | None = None,
        blocked_node_ids: set[str] | None = None,
    ) -> None:
        super().__init__(base)
        self._node_packs = dict(node_packs)
        self._excluded_node_id = excluded_node_id
        self._blocked_node_ids = set(blocked_node_ids or ())

    def is_node_blocked(self, node: GraphNode) -> bool:
        if self._excluded_node_id is not None and node.id == self._excluded_node_id:
            return False
        return node.id in self._blocked_node_ids

    def get_for_node(self, node: GraphNode) -> PackHandle | None:
        if self._excluded_node_id is not None and node.id == self._excluded_node_id:
            return None
        return self._node_packs.get(node.id)


def packs_by_key_from_catalog(
    catalog: list[dict[str, Any]] | dict[tuple[str, str], dict[str, Any]],
) -> dict[tuple[str, str], PackHandle]:
    """Build the ``PackHandle`` index used by validation + tag resolution.

    Accepts either the raw list returned by ``NodeRegistry.catalog_json``
    or a pre-keyed dict of the same entries. The tag-resolution helpers
    take a ``PackHandle`` map; without this common builder every caller
    would recopy the tuple-conversion boilerplate.
    """

    if isinstance(catalog, list):
        entries = {(c["name"], c["version"]): c for c in catalog}
    else:
        entries = catalog

    return alias_index(
        {
            key: PackHandle(
                inputs={
                    n: InputPortView(
                        tags=tuple(i["tags"]),
                        required=bool(i.get("required", True)),
                        inline=i.get("inline"),
                        inline_default=i.get("inline_default"),
                        storage=i.get("storage", "dir"),
                        arrayed=bool(i.get("arrayed", False)),
                        scalar=bool(i.get("scalar", False)),
                        dim_labels=tuple(i.get("dim_labels", []) or []),
                        content_dims_from=i.get("content_dims_from"),
                        require_axis_label_match=i.get("require_axis_label_match", True),
                        any_of=tuple(
                            (
                                tuple(v.get("tags", [])),
                                bool(v.get("arrayed", False)),
                                tuple(v.get("dim_labels", []) or []),
                            )
                            for v in (i.get("any_of") or [])
                        ),
                    )
                    for n, i in entry.get("inputs", {}).items()
                },
                outputs={
                    n: OutputPortView(
                        tags=tuple(o["tags"]),
                        arrayed=bool(o.get("arrayed", False)),
                        tags_from=o.get("tags_from"),
                        scalar=bool(o.get("scalar", False)),
                        dim_labels=tuple(o.get("dim_labels", []) or []),
                        dim_labels_from=o.get("dim_labels_from"),
                        dim_labels_from_input=o.get("dim_labels_from_input"),
                        dim_labels_drop_outer=int(o.get("dim_labels_drop_outer") or 0),
                    )
                    for n, o in entry.get("outputs", {}).items()
                },
                arrayable=bool(entry.get("arrayable", False)),
                param_defaults={
                    name: spec["default"]
                    for name, spec in (entry.get("params") or {}).items()
                    if isinstance(spec, dict) and "default" in spec
                },
            )
            for key, entry in entries.items()
        }
    )


async def resolve_handle_output_tags(
    store: WorkflowStore,
    packs_by_key: dict[tuple[str, str], PackHandle],
    *,
    snapshot_id: str | None,
    workflow_id: str | None,
    graph_node_id: str | None,
    port_name: str | None,
    raw_tags: list[str],
) -> list[str]:
    """Runtime tag resolution for one output-port handle.

    Generic utility packs (regroup / arrayfy / get-index) declare their
    output tags as ``[any]`` + ``tags_from: <input>`` so the effective
    element type is decided by the caller's wiring. The registry's
    catalog serves the manifest declaration verbatim, which leaves the
    handle typed as ``any`` and hides its true class from downstream
    tag-driven decisions (viewer registry, dim-size probes, chip labels).

    This helper walks the workflow snapshot the same way validation
    does — via :func:`effective_output_tags` — so ``handle_register``
    and the fan-out aggregate path can store the *resolved* tags in the
    handle book. All read paths (`GET /api/handles/{id}`, summary,
    artifacts) then see runtime truth.

    Best-effort semantics: any missing context (no snapshot/workflow,
    node not in graph, pack not in catalog) → returns ``raw_tags``
    unchanged so callers stay compatible. The fast path short-circuits
    when ``raw_tags`` has no ``any`` wildcard, since only ``tags_from``
    outputs put ``any`` on the wire; concrete tags are already truth.
    """

    if graph_node_id is None or port_name is None:
        return raw_tags
    if ANY_TAG not in raw_tags:
        return raw_tags

    graph = None
    if snapshot_id:
        snap = await store.get_snapshot(snapshot_id)
        if snap is not None:
            graph = snap.graph
    if graph is None and workflow_id:
        draft = await store.get_draft(workflow_id)
        if draft is not None:
            graph = draft.graph
    if graph is None:
        return raw_tags

    node_by_id = {n.id: n for n in graph.nodes}
    node = node_by_id.get(graph_node_id)
    if node is None:
        return raw_tags
    pack = port_view(node, packs_by_key)
    if pack is None:
        return raw_tags

    resolved = effective_output_tags(node, pack, port_name, graph, node_by_id, packs_by_key)
    return resolved if resolved else raw_tags


def validate_snapshot(
    graph: WorkflowGraph,
    *,
    packs_by_key: dict[tuple[str, str], PackHandle],
    online_node_ids: set[str],
    packs_offered_by_node: dict[str, set[tuple[str, str]]],
    target_node_id: str | None = None,
    historical_node_packs: dict[str, PackHandle] | None = None,
    blocked_live_nodes: set[str] | None = None,
) -> list[ValidationIssue]:
    """Run every validation rule from ``docs/workflow-schema.md#validation-rules``.

    Empty list = OK. Non-empty = collect and return; caller renders 4xx.
    When ``target_node_id`` is provided, checks global DAG validity plus the
    target node and its incoming edges, matching a full validation filtered to
    ``{"graph", f"node:{target_node_id}", *(f"edge:{e.id}" for incoming)}``.
    """

    from hololab.constants import (
        is_conditional,
        is_constant,
        is_portal,
        is_portal_in,
        is_portal_out,
    )
    from hololab.gateway.conditional import (
        IF_FALSE_PORT,
        IF_TRUE_PORT,
        evaluate_if_node,
        resolve_graph_routing,
        resolve_graph_variables,
    )
    from hololab.gateway.port_type_ir import UnknownType
    from hololab.gateway.portals import (
        PORTAL_IN_PORT,
        portal_out_reference_error,
        portal_source_id,
    )

    issues: list[ValidationIssue] = []
    node_by_id = {n.id: n for n in graph.nodes}
    routing = resolve_graph_routing(graph, use_frozen=True)
    aliases = alias_index(packs_by_key)
    offered_counts_by_node: dict[str, dict[tuple[str, str], int]] = {}
    for nid, offered_packs in packs_offered_by_node.items():
        counts: dict[tuple[str, str], int] = defaultdict(int)
        for p in offered_packs:
            counts[package_key(*p)] += 1
        offered_counts_by_node[nid] = counts

    if target_node_id is not None:
        from hololab.gateway.conditional import (
            is_unselected_if_input_edge,
            resolve_target_routing,
        )

        target_routing = (
            resolve_target_routing(graph, target_node_id, base_routing=routing)
            if target_node_id in routing.inactive_nodes
            else routing
        )
        checked_ids: set[str] = {target_node_id} if target_node_id in node_by_id else set()
        # Include any IF and portal nodes feeding into target_node_id (transitively) so
        # condition errors, broken portal refs, or unconnected inputs surface clearly.
        stack = list(checked_ids)
        while stack:
            cur_id = stack.pop()
            cur_node = node_by_id.get(cur_id)
            if cur_node is not None and is_portal_out(cur_node):
                src_portal_id = portal_source_id(cur_node)
                if (
                    src_portal_id
                    and src_portal_id in node_by_id
                    and src_portal_id not in checked_ids
                ):
                    checked_ids.add(src_portal_id)
                    stack.append(src_portal_id)
            for e in graph.edges:
                if e.target == cur_id and not is_unselected_if_input_edge(
                    graph, target_routing, e, node_by_id=node_by_id
                ):
                    src = node_by_id.get(e.source)
                    if (
                        src is not None
                        and (is_conditional(src) or is_portal(src))
                        and src.id not in checked_ids
                    ):
                        checked_ids.add(src.id)
                        stack.append(src.id)
        nodes_to_check = [node_by_id[nid] for nid in checked_ids if nid in node_by_id]
    else:
        target_routing = routing
        nodes_to_check = [n for n in graph.nodes if n.id not in routing.inactive_nodes]

    checked_node_ids = {n.id for n in nodes_to_check}

    def _portal_out_has_consumer(portal_out_id: str) -> bool:
        if target_node_id is not None:
            return portal_out_id != target_node_id and portal_out_id in checked_node_ids
        return any(
            e.source == portal_out_id
            and e.id not in routing.inactive_edges
            and e.target in node_by_id
            for e in graph.edges
        )

    # Rules 1 + 2: pack exists on assigned node (views, constants, portals, and IF have neither).
    for node in nodes_to_check:
        from hololab.constants import constant_value

        if is_portal_in(node):
            continue
        if is_portal_out(node):
            ref_err = portal_out_reference_error(
                node, node_by_id, require_bound=_portal_out_has_consumer(node.id)
            )
            if ref_err:
                issues.append(ValidationIssue(where=f"node:{node.id}", message=ref_err))
            continue

        if is_conditional(node):
            decision = target_routing.decisions.get(node.id)
            if decision is None:
                resolved_vars, declared_vars = resolve_graph_variables(graph)
                decision = evaluate_if_node(node, graph, resolved_vars, declared_vars)
            if decision.status != "resolved":
                issues.append(
                    ValidationIssue(
                        where=f"node:{node.id}",
                        message=decision.error or "IF 条件表达式无效",
                    )
                )
            continue
        if is_constant(node):
            try:
                constant_value(node.operation, node.params)
            except ValueError as exc:
                issues.append(ValidationIssue(where=f"node:{node.id}", message=str(exc)))
            continue
        if not is_algorithm_node(node):
            continue
        key = package_key(node.algorithm_name, node.algorithm_version)
        node_offered = offered_counts_by_node.get(node.assigned_node_id or "", {})
        if node.kind != "intrinsic" and node_offered.get(key, 0) > 1:
            issues.append(
                ValidationIssue(
                    where=f"node:{node.id}",
                    message=f"ambiguous package aliases for {key[0]}@{key[1]}",
                )
            )
            continue
        if node.kind != "intrinsic" and key not in aliases:
            issues.append(
                ValidationIssue(
                    where=f"node:{node.id}",
                    message=f"no online node offers pack {key[0]}@{key[1]}",
                )
            )
            continue
        if node.assigned_node_id is None:
            issues.append(
                ValidationIssue(
                    where=f"node:{node.id}",
                    message="assigned_node_id is required at run time",
                )
            )
            continue
        if node.assigned_node_id not in online_node_ids:
            issues.append(
                ValidationIssue(
                    where=f"node:{node.id}",
                    message=f"assigned compute node {node.assigned_node_id!r} is not online",
                )
            )
            continue
        if node.kind != "intrinsic" and key not in node_offered:
            issues.append(
                ValidationIssue(
                    where=f"node:{node.id}",
                    message=(
                        f"compute node {node.assigned_node_id!r} does not offer "
                        f"pack {key[0]}@{key[1]}"
                    ),
                )
            )

    edge_packs: dict[tuple[str, str], PackHandle] = (
        _NodeScopedPackIndex(
            packs_by_key,
            historical_node_packs or {},
            excluded_node_id=target_node_id,
            blocked_node_ids=blocked_live_nodes,
        )
        if target_node_id is not None and (historical_node_packs or blocked_live_nodes)
        else packs_by_key
    )

    for node in nodes_to_check:
        if node.kind == "intrinsic" and node.operation == "array-assemble":
            from hololab.gateway.array_assemble import resolve

            try:
                resolve(node, graph, node_by_id, edge_packs, strict=True)
            except ValueError as exc:
                issues.append(ValidationIssue(where=f"node:{node.id}", message=str(exc)))

    # Rule 3: DAG.
    try:
        topological_order(graph)
    except GraphCycle as exc:
        issues.append(ValidationIssue(where="graph", message=str(exc)))

    # Rules 4 + 5: edge endpoints resolve, tag compatibility.
    if target_node_id is not None:
        from hololab.gateway.conditional import is_unselected_if_input_edge

        edges_to_check = [
            e
            for e in graph.edges
            if e.target in checked_node_ids
            and not is_unselected_if_input_edge(graph, target_routing, e, node_by_id=node_by_id)
        ]
    else:
        edges_to_check = [e for e in graph.edges if e.id not in routing.inactive_edges]
    resolved_types_cache: dict[str, Any] = {}

    def _port_types(n, pack):
        cached = resolved_types_cache.get(n.id)
        if cached is None:
            cached, _ = resolved_port_types(n, pack, graph, node_by_id, edge_packs)
            resolved_types_cache[n.id] = cached
        return cached

    incoming_edges: dict[tuple[str, str], list[str]] = defaultdict(list)
    for edge in edges_to_check:
        src = node_by_id.get(edge.source)
        tgt = node_by_id.get(edge.target)
        if src is None or tgt is None:
            issues.append(
                ValidationIssue(
                    where=f"edge:{edge.id}",
                    message="edge references an unknown node id",
                )
            )
            continue
        if src.kind == "comment" or tgt.kind == "comment":
            issues.append(
                ValidationIssue(
                    where=f"edge:{edge.id}",
                    message="comment nodes have no input or output ports",
                )
            )
            continue
        # A view is a leaf sticker with precisely one input. It intentionally
        # accepts every runtime handle shape: the viewer dispatches from the
        # registered handle tags, not a fake ``any`` manifest port.
        if tgt.kind == "view":
            if edge.targetHandle != "in":
                issues.append(
                    ValidationIssue(
                        where=f"edge:{edge.id}", message="view target handle must be 'in'"
                    )
                )
            if not is_algorithm_node(src) or is_portal_in(src):
                issues.append(
                    ValidationIssue(
                        where=f"edge:{edge.id}",
                        message="a view input must originate at an algorithm output",
                    )
                )
            incoming_edges[(edge.target, edge.targetHandle)].append(edge.id)
            continue
        if src.kind == "view":
            issues.append(
                ValidationIssue(where=f"edge:{edge.id}", message="view nodes have no output ports")
            )
            continue
        if is_portal_in(src):
            issues.append(
                ValidationIssue(
                    where=f"edge:{edge.id}",
                    message="传送门入口没有输出端口，请使用传送门出口引用该入口",  # noqa: RUF001
                )
            )
            continue
        if is_portal_out(tgt):
            issues.append(
                ValidationIssue(
                    where=f"edge:{edge.id}",
                    message="传送门出口没有输入端口，请通过选择入口节点建立引用",  # noqa: RUF001
                )
            )
            continue
        src_pack = port_view(src, edge_packs)
        tgt_pack = port_view(tgt, packs_by_key)
        if tgt_pack is None:
            continue  # already reported above
        if src_pack is None:
            if target_node_id is not None:
                is_blocked = hasattr(edge_packs, "is_node_blocked") and edge_packs.is_node_blocked(
                    src
                )
                reason = (
                    "已漂移或历史接口声明校验失败，且缺少当前 Case 可验证的历史接口声明"  # noqa: RUF001
                    if is_blocked
                    else "已不在当前目录且缺少当前 Case 可验证的历史接口声明"
                )
                issues.append(
                    ValidationIssue(
                        where=f"edge:{edge.id}",
                        message=(
                            f"上游节点 {src.id} 使用的旧包 "
                            f"{src.algorithm_name}@{src.algorithm_version} "
                            f"{reason}，无法校验输入 {edge.targetHandle!r}"  # noqa: RUF001
                        ),
                    )
                )
                incoming_edges[(edge.target, edge.targetHandle)].append(edge.id)
            continue  # already reported above in whole-graph mode
        if edge.sourceHandle not in src_pack.outputs:
            issues.append(
                ValidationIssue(
                    where=f"edge:{edge.id}",
                    message=(
                        f"source node has no output port {edge.sourceHandle!r} "
                        f"(pack {src.algorithm_name}@{src.algorithm_version})"
                    ),
                )
            )
            continue
        if edge.targetHandle not in tgt_pack.inputs:
            issues.append(
                ValidationIssue(
                    where=f"edge:{edge.id}",
                    message=(
                        f"target node has no input port {edge.targetHandle!r} "
                        f"(pack {tgt.algorithm_name}@{tgt.algorithm_version})"
                    ),
                )
            )
            continue
        src_out = src_pack.outputs[edge.sourceHandle]
        tgt_in = tgt_pack.inputs[edge.targetHandle]
        # Compare structured aggregate values. Broadcasting preserves the
        # invocation declaration rather than relaxing its required shape.
        source_types = _port_types(src, src_pack)
        target_types = _port_types(tgt, tgt_pack)
        source_type = source_types.outputs[edge.sourceHandle].views.aggregate
        target_type = target_types.inputs[edge.targetHandle].views.aggregate
        from hololab.gateway.port_type_ir import ArrayType, UnionType, mapped_union_matches

        if (
            isinstance(target_type, ArrayType)
            and isinstance(target_type.element, UnionType)
            and tgt.arrayed_toggle
            and tgt_pack.arrayable
            and not tgt_in.scalar
        ):
            matches = mapped_union_matches(
                source_type,
                target_type,
                tags_compatible,
                require_axis_label_match=tgt_in.require_axis_label_match,
            )
            if len(matches) > 1:
                issues.append(
                    ValidationIssue(
                        where=f"edge:{edge.id}",
                        message="ambiguous any_of branch for arrayed fan-out",
                    )
                )
            matches_type = bool(matches)
        else:
            matches_type = compatible(
                source_type,
                target_type,
                tags_compatible,
                broadcast=tgt_in.scalar,
                require_axis_label_match=tgt_in.require_axis_label_match,
            )
        if not matches_type:
            if isinstance(source_type, UnknownType) and is_portal_out(src):
                ref_err = portal_out_reference_error(src, node_by_id, require_bound=True)
                if ref_err:
                    msg = ref_err
                elif source_type.reason == "portal-cycle":
                    msg = f"传送门 {src.id} 存在循环引用"
                else:
                    src_pid = portal_source_id(src)
                    msg = f"传送门入口 {src_pid!r} 未连接有效上游输入"
                issues.append(ValidationIssue(where=f"edge:{edge.id}", message=msg))
                incoming_edges[(edge.target, edge.targetHandle)].append(edge.id)
                continue
            if isinstance(source_type, UnknownType) and is_conditional(src):
                decision = routing.decisions.get(src.id)
                if decision is not None and decision.status != "resolved" and decision.error:
                    msg = f"IF 节点 {src.id} 条件错误：{decision.error}"  # noqa: RUF001
                elif decision is not None and decision.selected_port:
                    msg = f"IF 节点 {src.id} 选中分支 {decision.selected_port!r} 未连接有效上游输入"
                else:
                    msg = f"IF 节点 {src.id} 输出类型无法解析"
                issues.append(ValidationIssue(where=f"edge:{edge.id}", message=msg))
                incoming_edges[(edge.target, edge.targetHandle)].append(edge.id)
                continue
            src_arr = source_type.kind == "array"
            tgt_arr = target_type.kind == "array"
            reason = (
                "arrayed cardinality mismatch"
                if src_arr != tgt_arr
                else "tag mismatch or dimension mismatch"
            )
            msg = f"{reason}: source is {render_type(source_type)}, target expects {render_type(target_type)}"
            if src_out.scalar and not src_arr and tgt_arr and not tgt_in.arrayed:
                msg += "; scalar output (scalar: true): declare scalar: true on the target input to broadcast"
            issues.append(ValidationIssue(where=f"edge:{edge.id}", message=msg))
        incoming_edges[(edge.target, edge.targetHandle)].append(edge.id)

    # Rule 6: required inputs wired exactly once.
    for node in nodes_to_check:
        if node.kind == "comment":
            continue
        if is_portal_out(node):
            continue
        if is_portal_in(node):
            all_portal_in: dict[str, list[str]] = defaultdict(list)
            for edge in graph.edges:
                if edge.target == node.id:
                    all_portal_in[edge.targetHandle].append(edge.id)
            for port_name, wires in all_portal_in.items():
                if port_name != PORTAL_IN_PORT:
                    issues.append(
                        ValidationIssue(
                            where=f"node:{node.id}",
                            message=f"传送门入口不支持输入端口 {port_name!r}（仅支持 '{PORTAL_IN_PORT}'）",  # noqa: RUF001
                        )
                    )
                elif len(wires) > 1:
                    issues.append(
                        ValidationIssue(
                            where=f"node:{node.id}",
                            message=f"input {port_name!r} has {len(wires)} incoming edges (exactly one is allowed)",
                        )
                    )
            used_by_active_out = any(
                is_portal_out(other)
                and portal_source_id(other) == node.id
                and _portal_out_has_consumer(other.id)
                for other in nodes_to_check
            )
            if used_by_active_out and not all_portal_in.get(PORTAL_IN_PORT):
                issues.append(
                    ValidationIssue(
                        where=f"node:{node.id}",
                        message=f"传送门入口 {node.id!r} 未连接上游输入",
                    )
                )
            continue
        if is_conditional(node):
            all_if_in: dict[str, list[str]] = defaultdict(list)
            for edge in graph.edges:
                if edge.target == node.id:
                    all_if_in[edge.targetHandle].append(edge.id)
            for port_name, wires in all_if_in.items():
                if port_name not in (IF_TRUE_PORT, IF_FALSE_PORT):
                    issues.append(
                        ValidationIssue(
                            where=f"node:{node.id}",
                            message=(
                                f"IF 节点不支持输入端口 {port_name!r}（仅支持 'true' / 'false'）"  # noqa: RUF001
                            ),
                        )
                    )
                elif len(wires) > 1:
                    issues.append(
                        ValidationIssue(
                            where=f"node:{node.id}",
                            message=f"input {port_name!r} has {len(wires)} incoming edges (exactly one is allowed)",
                        )
                    )
            decision = routing.decisions.get(node.id)
            if decision is not None and decision.status == "resolved" and decision.selected_port:
                selected_wires = all_if_in.get(decision.selected_port, [])
                if not selected_wires:
                    issues.append(
                        ValidationIssue(
                            where=f"node:{node.id}",
                            message=f"IF 节点选中分支 {decision.selected_port!r} 未连接输入",
                        )
                    )
            continue
        if node.kind == "view":
            wires = incoming_edges.get((node.id, "in"), [])
            if len(wires) != 1:
                issues.append(
                    ValidationIssue(
                        where=f"node:{node.id}",
                        message="view nodes require exactly one incoming 'in' edge",
                    )
                )
            continue
        pack = port_view(node, packs_by_key)
        if pack is None:
            continue
        from hololab.inline_values import effective_inline

        try:
            literals = effective_inline(node, graph, pack)
        except ValueError as exc:
            issues.append(ValidationIssue(where=f"node:{node.id}", message=str(exc)))
            literals = {}
        for port_name, port in pack.inputs.items():
            wires = incoming_edges.get((node.id, port_name), [])
            if port.required and not wires and port_name not in literals:
                issues.append(
                    ValidationIssue(
                        where=f"node:{node.id}",
                        message=f"required input {port_name!r} is not connected",
                    )
                )
            if len(wires) > 1:
                issues.append(
                    ValidationIssue(
                        where=f"node:{node.id}",
                        message=(
                            f"input {port_name!r} has {len(wires)} incoming edges "
                            "(exactly one is allowed)"
                        ),
                    )
                )

    return issues


def issues_to_json(issues: list[ValidationIssue]) -> list[dict[str, str]]:
    return [{"where": i.where, "message": i.message} for i in issues]


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------


def downstream_closure(graph: WorkflowGraph, start_id: str) -> set[str]:
    """Return the set of node ids reachable from ``start_id`` following edges.

    Includes ``start_id`` itself. Used by rerun-from-node to decide
    which nodes must be re-executed (start + everything it feeds into,
    transitively). Nodes not in this set are "reusable" — their old
    outputs are still valid because nothing that depends on them is
    re-executing.
    """

    return downstream_closures(graph, {start_id})


def downstream_closures(graph: WorkflowGraph, start_ids: set[str]) -> set[str]:
    """Union of individual downstream closures using one adjacency index."""
    from hololab.gateway.portals import portal_virtual_links

    if not start_ids:
        return set()
    node_ids = {n.id for n in graph.nodes if is_algorithm_node(n)}
    roots = start_ids & node_ids
    if not roots:
        return set()
    outgoing: dict[str, list[str]] = defaultdict(list)
    for e in graph.edges:
        if e.source in node_ids and e.target in node_ids:
            outgoing[e.source].append(e.target)
    for src_id, dst_id in portal_virtual_links(graph):
        if src_id in node_ids and dst_id in node_ids:
            outgoing[src_id].append(dst_id)
    seen: set[str] = set()
    stack = list(roots)
    while stack:
        curr = stack.pop()
        if curr in seen:
            continue
        seen.add(curr)
        for nxt in outgoing.get(curr, []):
            if nxt not in seen:
                stack.append(nxt)
    return seen


def graph_from_json(raw: str) -> WorkflowGraph:
    return WorkflowGraph.model_validate(json.loads(raw))


def graph_to_json(graph: WorkflowGraph) -> str:
    return graph.model_dump_json(exclude_none=True)


# ---------------------------------------------------------------------------
# Agent-shaped graph serialization
# ---------------------------------------------------------------------------
#
# The wire ``WorkflowGraph`` is fine for the React canvas, but agents
# reasoning over it hit three papercuts that make attention drop out on
# long graphs: cryptic auto-generated node ids in edges, no execution
# order, and no compact "here's the whole chain" summary. The dict below
# adds those affordances without changing the underlying storage.
#
# See docs/architecture.md#agent-serialization for the design decision.


def _mermaid_labels(graph: WorkflowGraph) -> dict[str, str]:
    """Best-effort short label per node — algorithm name + short id suffix.

    Two nodes running the same pack get a disambiguating suffix so the
    ``topology_text`` stays unambiguous.
    """

    by_algo: dict[str, int] = {}
    labels: dict[str, str] = {}
    for n in graph.nodes:
        if is_portal_in(n):
            labels[n.id] = f"portal-in:{n.id}"
            continue
        if is_portal_out(n):
            from hololab.gateway.portals import portal_source_id

            pid = portal_source_id(n)
            labels[n.id] = f"portal-out({pid or 'unbound'}):{n.id}"
            continue
        base = n.title or n.algorithm_name or ("comment" if n.kind == "comment" else "view")
        seen = by_algo.get(base, 0)
        by_algo[base] = seen + 1
        # First occurrence gets the bare name; later ones get "algo#N".
        labels[n.id] = base if seen == 0 else f"{base}#{seen + 1}"
    return labels


def _topology_text(graph: WorkflowGraph, labels: dict[str, str]) -> str:
    """Compact one-line-per-edge rendering of the DAG for agent readers.

    Example output for a linear 4-node chain::

        builtin/single-video-source[video-source]
          → video-to-colmap[video-source → colmap]
          → stg-train[colmap → stg_model]
          → stg-to-splatv[stg_model → splatv]

    For non-linear DAGs we render one line per edge (``src[port] → dst[port]``);
    this is uglier but unambiguous, and agents don't need pretty output.
    """

    from hololab.gateway.portals import portal_virtual_links

    portal_links = [
        (src_id, dst_id)
        for src_id, dst_id in portal_virtual_links(graph)
        if src_id in labels and dst_id in labels
    ]
    if not graph.edges and not portal_links:
        if not graph.nodes:
            return ""
        # Standalone nodes — just list them.
        return "\n".join(f"[isolated] {labels[n.id]}" for n in graph.nodes)

    # Drop edges whose source or target was deleted from graph.nodes without
    # cascading the deletion to the edge list.  This can happen when a node
    # is removed on the frontend and the PUT payload arrives with the edge
    # still in the array (race, partial save, or legacy import).
    # topological_order already guards this way (line 414); we mirror it here.
    valid_edges = [e for e in graph.edges if e.source in labels and e.target in labels]
    if not valid_edges and not portal_links:
        # All edges are dangling — fall back to isolated-node listing.
        return "\n".join(f"[isolated] {labels[n.id]}" for n in graph.nodes)

    # Build adjacency once so we can spot linear chains.
    outgoing: dict[str, list[GraphEdge]] = defaultdict(list)
    incoming: dict[str, list[GraphEdge]] = defaultdict(list)
    for e in valid_edges:
        outgoing[e.source].append(e)
        incoming[e.target].append(e)

    # If every node has in-degree ≤ 1 and out-degree ≤ 1 (and no portals) → true linear chain.
    is_linear = not portal_links and all(
        len(incoming.get(n.id, [])) <= 1 and len(outgoing.get(n.id, [])) <= 1 for n in graph.nodes
    )

    if is_linear:
        # Walk from the head (in-degree 0).
        heads = [n.id for n in graph.nodes if not incoming.get(n.id)]
        if len(heads) == 1:
            parts: list[str] = []
            cur = heads[0]
            first = True
            while True:
                out_edges = outgoing.get(cur, [])
                if first:
                    if out_edges:
                        parts.append(f"{labels.get(cur, cur)}[{out_edges[0].sourceHandle}]")
                    else:
                        parts.append(labels.get(cur, cur))
                    first = False
                else:
                    in_edges = incoming.get(cur, [])
                    in_port = in_edges[0].targetHandle if in_edges else "?"
                    if out_edges:
                        parts.append(
                            f"{labels.get(cur, cur)}[{in_port} → {out_edges[0].sourceHandle}]"
                        )
                    else:
                        parts.append(f"{labels.get(cur, cur)}[{in_port}]")
                if not out_edges:
                    break
                cur = out_edges[0].target
            return "\n  → ".join(parts)

    # Fallback: one line per edge — order by source topsort if possible.
    try:
        order = topological_order(graph)
        node_order = {nid: i for i, nid in enumerate(order)}
        edges_sorted = sorted(
            valid_edges,
            key=lambda e: (node_order.get(e.source, 1_000_000), e.sourceHandle),
        )
    except GraphCycle:
        edges_sorted = list(valid_edges)
    lines = []
    for e in edges_sorted:
        lines.append(
            f"{labels.get(e.source, e.source)}[{e.sourceHandle}] "
            f"→ {labels.get(e.target, e.target)}[{e.targetHandle}]"
        )
    for src_id, dst_id in portal_links:
        lines.append(f"{labels.get(src_id, src_id)}[portal] ⇢ {labels.get(dst_id, dst_id)}[out]")
    return "\n".join(lines)


def _effective_output_fields(
    node: GraphNode,
    pack: PackHandle,
    graph: WorkflowGraph,
    node_by_id: dict[str, GraphNode],
    packs_by_key: dict[tuple[str, str], PackHandle],
) -> dict[str, dict[str, Any]]:
    """Per-output-port resolved type: ``{port: {tags, arrayed, dim_labels}}``.

    Runs the same three resolvers used at handle-register / validation time
    (:func:`effective_output_tags`, :func:`effective_output_dim_labels`,
    :func:`effective_port_arrayed`) so agents reading the graph and the
    canvas rendering it see the *effective* type of every ``tags_from`` /
    ``dim_labels_from`` port, not the manifest's raw ``["any"]`` +
    ``dim_labels=[]`` declaration. Each resolver runs with its own
    ``visited`` set — mixing them (as the earlier frontend walk did)
    caused the tag walk to hit the dim-label walk's cycle-guard and
    fall back to ``"any"`` when a port's ``tags_from`` and
    ``dim_labels_from_input`` referenced the same upstream input.
    """

    out: dict[str, dict[str, Any]] = {}
    for port_name, port in pack.outputs.items():
        tags = effective_output_tags(node, pack, port_name, graph, node_by_id, packs_by_key)
        dim_labels = effective_output_dim_labels(
            node, pack, port_name, graph, node_by_id, packs_by_key
        )
        # For dim_labels_from_input ports (``get-index``): the manifest
        # declares ``arrayed: false`` because the DEFAULT case (1-D input,
        # drop_outer=1) yields a scalar. But when the wired input is 2-D
        # the walked result still has one arrayed dim left, and the port
        # is effectively arrayed. Mirror the frontend walk: when
        # dim_labels_from_input is set and the walk resolved, cardinality
        # follows the shape (nonzero derived layers → arrayed). Otherwise
        # fall back to the static effective_port_arrayed rule.
        if port.dim_labels_from_input and dim_labels is not None:
            arrayed = len(dim_labels) > 0
        else:
            arrayed = effective_port_arrayed(
                port.arrayed,
                pack.arrayable,
                node.arrayed_toggle,
                port.scalar,
                is_output=True,
            )
        out[port_name] = {
            "tags": list(tags),
            "arrayed": bool(arrayed),
            "dim_labels": list(dim_labels) if dim_labels is not None else [],
        }
    return out


def resolved_port_types(
    node: GraphNode,
    pack: PackHandle,
    graph: WorkflowGraph,
    node_by_id: dict[str, GraphNode],
    packs_by_key: dict[tuple[str, str], PackHandle],
) -> tuple[PortTypes, dict[str, dict[str, Any]]]:
    """Single normalization result used by validation and graph/resolve APIs.

    Legacy resolved fields remain a lossless projection, not a re-rendering.
    Aggregate fields are already lifted: never wrap them a second time.
    """
    if node.kind == "intrinsic" and node.operation == "array-assemble":
        from hololab.gateway.array_assemble import resolved_ports

        return resolved_ports(node, graph, node_by_id, packs_by_key)
    if node.kind == "intrinsic" and node.operation == "if":
        from hololab.gateway.conditional import resolve_if_port_types

        return resolve_if_port_types(node, graph, node_by_id, packs_by_key)
    if is_portal(node):
        from hololab.gateway.portals import resolve_portal_port_types

        return resolve_portal_port_types(node, graph, node_by_id, packs_by_key)
    outputs = _effective_output_fields(node, pack, graph, node_by_id, packs_by_key)
    fanout = pack.arrayable and node.arrayed_toggle
    groups = {}
    for direction, ports in (("inputs", pack.inputs), ("outputs", pack.outputs)):
        group = {}
        for name, port in ports.items():
            raw = {k: v for k, v in asdict(port).items() if k in Declaration.model_fields}
            if direction == "inputs" and port.any_of:
                raw["any_of"] = [
                    {"tags": list(tags), "arrayed": arrayed, "dim_labels": list(labels)}
                    for tags, arrayed, labels in port.any_of
                ]
            declaration = Declaration.model_validate(raw)
            fields = (
                outputs[name]
                if direction == "outputs"
                else {
                    "tags": list(port.tags),
                    "dim_labels": ([""] if fanout and not port.scalar else [])
                    + (list(port.dim_labels) or ([""] if port.arrayed else [])),
                    "arrayed": effective_port_arrayed(
                        port.arrayed, pack.arrayable, node.arrayed_toggle, port.scalar
                    ),
                }
            )
            participation = "none"
            if fanout:
                participation = (
                    "collect-output"
                    if direction == "outputs"
                    else ("broadcast-input" if port.scalar else "map-input")
                )
            aggregate = from_legacy(fields["tags"], fields["arrayed"], fields["dim_labels"])
            if direction == "inputs" and port.any_of:
                from hololab.gateway.port_type_ir import UnionType, wrap_array

                aggregate = UnionType(
                    variants=[
                        from_legacy(list(tags), arrayed, list(labels))
                        for tags, arrayed, labels in port.any_of
                    ]
                )
                if fanout and not port.scalar:
                    aggregate = wrap_array(aggregate)
            views = views_from_aggregate(aggregate, participation)
            group[name] = PortTypeIR(
                declaration=declaration, views=views, runtime=unknown_runtime()
            )
        groups[direction] = group
    return PortTypes(**groups), outputs


def _resolved_outputs_for_node(node, pack, graph, node_by_id, packs_by_key):
    return resolved_port_types(node, pack, graph, node_by_id, packs_by_key)[1]


@type_read_batch
def agent_graph_dict(
    graph: WorkflowGraph,
    packs_by_key: dict[tuple[str, str], PackHandle] | None = None,
    *,
    latest_runs: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return an agent-friendly dict view of ``graph``.

    Shape matches :class:`hololab.gateway.models.WorkflowGraphOut`:
      * ``nodes`` in topological order when the graph is a DAG (else
        input order),
      * ``edges`` with ``source_label`` / ``target_label`` denormalized,
      * ``is_dag`` boolean,
      * ``topology_text`` compact readable rendering.

    When ``packs_by_key`` is supplied every node also carries a
    ``resolved_outputs`` map — the same ``tags_from`` / ``dim_labels_from``
    resolution the gateway runs at handle-register / validation time.
    Agents inspecting a graph then get the effective element type for
    every port without walking the wire themselves, and the frontend
    reads it as ground truth so its chip never has to duplicate the
    resolver (the old duplicate had a shared-``visited`` bug that
    surfaced generic-utility ports as ``any`` even when the upstream
    was a concrete ``image`` tag). When ``packs_by_key`` is None,
    ``resolved_outputs`` is omitted — callers that don't have a catalog
    handy still get the plain graph.

    When ``latest_runs`` is supplied (map of graph_node_id → LatestRun
    dict from :func:`latest_runs_for_workflow` /
    :func:`latest_runs_for_snapshot`) every node also carries a
    ``latest_run`` field with the most recent job attributed to that
    slot plus its produced handles (id + resolved tags + chip facts).
    This closes the "agents ask for the graph; the graph doesn't tell
    them what the last run produced" gap the frontend used to paper
    over by aggregating multiple endpoints. Nodes with no run history
    (never dispatched / a workflow with zero snapshots) leave
    ``latest_run: null``.

    The wire fields (id, algorithm_name, etc) are unchanged so this can
    drop into any endpoint response that used to hand back ``graph.model_dump()``.
    """

    labels = _mermaid_labels(graph)
    by_id = {n.id: n for n in graph.nodes}

    try:
        order = topological_order(graph)
        is_dag = True
        # topological_order returns ids that exist in the graph;
        # isolated / cycle-ish leftovers stay at the tail preserving input order.
        ordered_ids = list(order)
        for n in graph.nodes:
            if n.id not in set(ordered_ids):
                ordered_ids.append(n.id)
    except GraphCycle:
        is_dag = False
        ordered_ids = [n.id for n in graph.nodes]

    ordered_nodes: list[dict[str, Any]] = []
    for nid in ordered_ids:
        n = by_id.get(nid)
        if n is None:
            continue
        # A view node has no algorithm identity.  Excluding unset optionals is
        # part of the wire discriminator: consumers must see ``kind: view``
        # without misleading ``algorithm_name: null`` fields.
        d = n.model_dump(exclude_none=True)
        if packs_by_key is not None and is_algorithm_node(n):
            pack = port_view(n, packs_by_key)
            if pack is not None:
                types, legacy_outputs = resolved_port_types(n, pack, graph, by_id, packs_by_key)
                d["resolved_outputs"] = legacy_outputs
                d["port_types"] = types.model_dump()
        from hololab.constants import constant_value, is_conditional, is_constant

        if is_constant(n):
            try:
                digest, value = constant_value(n.operation, n.params)
                d["constant"] = {"status": "ready", "digest": digest, "value": value}
            except ValueError as exc:
                d["constant"] = {"status": "invalid", "error": str(exc)}
        if is_conditional(n):
            from hololab.gateway.conditional import (
                evaluate_if_node,
                resolve_graph_routing,
                resolve_graph_variables,
            )

            routing = resolve_graph_routing(graph, use_frozen=True)
            decision = routing.decisions.get(n.id)
            if decision is None:
                resolved_vars, declared_vars = resolve_graph_variables(graph)
                decision = evaluate_if_node(n, graph, resolved_vars, declared_vars)
            d["conditional"] = {
                **decision.to_dict(),
                "active": n.id in routing.active_nodes,
            }
        if is_portal(n):
            from hololab.gateway.conditional import resolve_graph_routing
            from hololab.gateway.portals import describe_portal_node

            routing = resolve_graph_routing(graph, use_frozen=True)
            d["portal"] = describe_portal_node(n, graph, routing=routing, node_by_id=by_id)
        if (
            latest_runs is not None
            and not is_constant(n)
            and not is_conditional(n)
            and not is_portal(n)
        ):
            # Explicit ``None`` on absence so the field is always present
            # on the wire — agents can then rely on ``node.latest_run``
            # existing without a ``hasattr``/``in`` dance.
            d["latest_run"] = latest_runs.get(nid)
        ordered_nodes.append(d)

    edges_out: list[dict[str, Any]] = []
    for e in graph.edges:
        d = e.model_dump()
        d["source_label"] = labels.get(e.source)
        d["target_label"] = labels.get(e.target)
        edges_out.append(d)

    return {
        "recipe_dependencies": graph.recipe_dependencies,
        "variables": {k: v.model_dump() for k, v in graph.variables.items()},
        "variable_values": graph.variable_values,
        "pinned_params": graph.pinned_params,
        "case_preview_nodes": graph.case_preview_nodes,
        "nodes": ordered_nodes,
        "edges": edges_out,
        "is_dag": is_dag,
        "topology_text": _topology_text(graph, labels),
    }


# ---------------------------------------------------------------------------
# Per-node "latest run" resolution
# ---------------------------------------------------------------------------


def _output_handle_specs(
    handles: Iterable[Handle],
    algorithm_name: str,
    algorithm_version: str,
    graph_node_id: str | None,
    *,
    registry: Any,
    graph: WorkflowGraph | None = None,
    packs_by_key: dict[tuple[str, str], PackHandle] | None = None,
) -> list[tuple[str, Handle, list[str] | None]]:
    """Resolve output port labels before computing their artifact facts.

    Graph-resolved labels preserve promoted dimensions such as the camera
    axis on a generic get-index output. The manifest covers older callers
    without graph context.
    """
    node_by_id: dict[str, GraphNode] = {n.id: n for n in graph.nodes} if graph is not None else {}
    resolver_node = node_by_id.get(graph_node_id) if graph_node_id else None
    resolver_pack = (
        port_view(resolver_node, packs_by_key)
        if packs_by_key is not None and resolver_node is not None
        else None
    )

    specs = []
    for h in handles:
        port = h.output_port_name
        if not port:
            continue
        # Prefer graph-resolved dim_labels so ``get-index.item`` (manifest
        # dim_labels=[]) reports ``["cam"]`` after the walk drops the
        # outer 'frame' layer — matches what the chip and the /summary
        # endpoint show. Static port-spec value is the fallback for
        # unit-test paths that call this without a graph.
        dim_labels: list[str] | None = None
        if (
            resolver_node is not None
            and resolver_pack is not None
            and graph is not None
            and packs_by_key is not None
        ):
            dim_labels = effective_output_dim_labels(
                resolver_node,
                resolver_pack,
                port,
                graph,
                node_by_id,
                packs_by_key,
            )
        if dim_labels is None:
            port_spec = registry.get_output_port_spec(algorithm_name, algorithm_version, port)
            dim_labels = list(port_spec.dim_labels) if port_spec is not None else None
        specs.append((port, h, dim_labels))
    return specs


def _output_handle_entry(handle, dim_labels, facts):
    return {
        "handle_id": handle.handle_id,
        "tags": list(handle.tags),
        "dim_labels": dim_labels,
        "deleted": handle.deleted_ts is not None,
        **facts,
    }


def _output_handle_facts(
    specs: Iterable[tuple[str, Handle, list[str] | None]], cache
) -> dict[str, dict[str, Any]]:
    """Build the compact per-port facts used by workflow and snapshot reads."""
    from hololab.gateway.handle_summary import HandleSummaryCache

    assert isinstance(cache, HandleSummaryCache)
    out: dict[str, dict[str, Any]] = {}
    for port, h, dim_labels in specs:
        facts = cache.get_or_compute(h, dim_labels=dim_labels)
        out[port] = _output_handle_entry(h, dim_labels, facts)
    return out


def _output_handle_facts_by_slot(specs_by_slot, cache) -> dict[str, dict[str, Any]]:
    return {slot: _output_handle_facts(specs, cache) for slot, specs in specs_by_slot.items()}


async def _preview_facts(specs_by_slot, cache) -> dict[str, dict[str, Any]]:
    if not any(specs_by_slot.values()):
        return {slot: {} for slot in specs_by_slot}
    return await to_thread.run_sync(
        _output_handle_facts_by_slot, specs_by_slot, cache, limiter=cache.preview_workers
    )


async def _snapshot_preview_facts(specs_by_slot, cache) -> dict[str, dict[str, Any]]:
    """Allow independent snapshot probes to share the existing preview budget."""
    if not any(specs_by_slot.values()):
        return {slot: {} for slot in specs_by_slot}

    # Small batches yield the shared limiter between requests. Keep each
    # handle in one batch so repeated references never start duplicate probes.
    probes = {}
    for specs in specs_by_slot.values():
        for _port, handle, labels in specs:
            probes.setdefault((handle.handle_id, tuple(labels or ())), (handle, labels))
    if len(probes) <= 4:
        return await _preview_facts(specs_by_slot, cache)

    work = iter(probes.items())
    facts = {}
    failed = asyncio.Event()

    def compute(batch):
        return {
            key: cache.get_or_compute(handle, dim_labels=labels) for key, (handle, labels) in batch
        }

    async def read_batches():
        try:
            while not failed.is_set():
                batch = list(islice(work, 4))
                if not batch:
                    return
                facts.update(
                    await to_thread.run_sync(compute, batch, limiter=cache.preview_workers)
                )
        except Exception:
            failed.set()
            raise

    from hololab.type_registry import registry

    with registry.read_batch():
        results = await asyncio.gather(read_batches(), read_batches(), return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result

    # Assemble in the original port order, including aliases and empty slots.
    return {
        slot: {
            port: _output_handle_entry(
                handle, labels, facts[(handle.handle_id, tuple(labels or ()))]
            )
            for port, handle, labels in specs
        }
        for slot, specs in specs_by_slot.items()
    }


async def latest_runs_for_workflow(
    workflow_id: str,
    *,
    db: Database,
    book: Any,
    registry: Any,
    cache: Any,
    graph: WorkflowGraph | None = None,
    packs_by_key: dict[tuple[str, str], PackHandle] | None = None,
) -> dict[str, dict[str, Any]]:
    """Latest job (across snapshots) per graph node for one workflow.

    Answers "for each canvas slot in this workflow, what did the most
    recent run produce there?" — the question every agent asks after
    reading the graph and every edge chip renders on the canvas. One
    SQL query enumerates the newest ``(graph_node_id, job_id,
    snapshot_id, state, fail_reason, snapshot_created_ts)`` tuple per
    slot; then we hydrate the produced handles via
    :func:`_output_handle_facts`.

    The returned dict is safe to inline into ``agent_graph_dict`` — see
    that function's ``latest_runs`` parameter.
    """

    # Per graph_node_id: the newest snapshot's attribution row + the
    # jobs table's state/fail_reason fields. Window-function-free so it
    # works on the SQLite version the gateway ships. The subquery picks
    # the winning ``(gnid, snapshot_created_ts, job_id)`` and the outer
    # JOIN pulls the state columns.
    # Prefer parent jobs over their shards when a fan-out attributed
    # BOTH to the same graph_node_id, then prefer the newest parent
    # generation. ``snapshot_jobs`` holds a row for the parent plus one
    # per shard; without the ``parent_job_id IS NULL`` tiebreaker,
    # ``sj.job_id DESC`` picks a random shard by UUID lex ordering — its
    # handles then point at one shard's element dir, so the summary probe
    # reports the shard-local shape (e.g. ``dim_sizes=[21]`` for a
    # per-cam file dir) instead of the parent's 2-D aggregate. And when a
    # rerun-from lands a second parent in the same snapshot (e.g. cancel
    # v0.4.0 → rerun with v0.4.1), ``j.created_ts DESC`` keeps the newest
    # parent — UUID lex alone would flip between the two by chance.
    # Non-fan-out slots have only a scalar parent row, so these extra
    # ORDER BY keys are a no-op there.
    sql = """
        WITH latest AS (
            SELECT sj.graph_node_id AS gnid,
                   sj.job_id AS job_id,
                   sj.snapshot_id AS snapshot_id,
                   s.created_ts AS snapshot_created_ts,
                   ROW_NUMBER() OVER (
                       PARTITION BY sj.graph_node_id
                       ORDER BY s.created_ts DESC,
                                CASE WHEN j.parent_job_id IS NULL THEN 0 ELSE 1 END,
                                j.created_ts DESC,
                                sj.job_id DESC
                   ) AS rn
            FROM snapshot_jobs sj
            JOIN snapshots s ON s.snapshot_id = sj.snapshot_id
            JOIN jobs j ON j.job_id = sj.job_id
            WHERE s.workflow_id = ? AND s.case_id IS NULL
        )
        SELECT l.gnid, l.job_id, l.snapshot_id, l.snapshot_created_ts,
               j.state, j.fail_reason,
               j.algorithm_name, j.algorithm_version, j.created_ts
        FROM latest l
        JOIN jobs j ON j.job_id = l.job_id
        WHERE l.rn = 1
    """
    with phase("workflow_job_ranking"):
        async with db.read() as conn, conn.execute(sql, (workflow_id,)) as cur:
            rows = await cur.fetchall()

    if graph is not None:
        from hololab.constants import is_conditional, is_constant

        visible_slots = {
            node.id for node in graph.nodes if not is_constant(node) and not is_conditional(node)
        }
        rows = [row for row in rows if row[0] in visible_slots]

    with phase("workflow_handle_lookup"):
        handles_by_job = await book.list_by_jobs([row[1] for row in rows])

    # Resolve port metadata against the event-loop-owned registry. Only the
    # filesystem summary work uses the thread-safe cache in a worker.
    with phase("workflow_handle_specs"):
        specs_by_slot = {
            row[0]: _output_handle_specs(
                handles_by_job.get(row[1], ()),
                row[6],
                row[7],
                row[0],
                registry=registry,
                graph=graph,
                packs_by_key=packs_by_key,
            )
            for row in rows
        }
    with phase("workflow_handle_facts"):
        facts_by_slot = await _preview_facts(specs_by_slot, cache)
    return _format_latest_runs(rows, facts_by_slot)


def _format_latest_runs(rows, facts_by_slot):
    out: dict[str, dict[str, Any]] = {}
    for (
        gnid,
        job_id,
        snapshot_id,
        snapshot_created_ts,
        state,
        fail_reason,
        alg_name,
        alg_version,
        job_created_ts,
    ) in rows:
        out[gnid] = {
            "job_id": job_id,
            "snapshot_id": snapshot_id,
            "snapshot_created_ts": snapshot_created_ts,
            "state": state,
            "fail_reason": fail_reason,
            "algorithm_name": alg_name,
            "algorithm_version": alg_version,
            "job_created_ts": job_created_ts,
            "output_handles": facts_by_slot[gnid],
        }
    return out


async def latest_runs_for_snapshot(
    snapshot_id: str,
    graph: WorkflowGraph,
    *,
    db: Database,
    book: Any,
    registry: Any,
    cache: Any,
    packs_by_key: dict[tuple[str, str], PackHandle] | None = None,
) -> dict[str, dict[str, Any]]:
    """``latest_runs`` scoped to one frozen snapshot.

    Snapshots aren't "latest" in the workflow-wide sense — they are the
    exact frozen run the caller is inspecting. Same output shape as
    :func:`latest_runs_for_workflow` so callers can hand the result to
    :func:`agent_graph_dict` interchangeably. Picks the freshest job
    per ``graph_node_id`` within THIS snapshot (fan-out generation
    scoping); non-fan-out slots yield the single attributed job.
    """

    # Parent-first is the PRIMARY key here, not a tiebreak. Rationale:
    # within a single snapshot, shards are created *after* their parent,
    # so ``j.created_ts DESC`` alone would consistently pick a shard.
    # The workflow-scoped variant can afford to sort by ``s.created_ts
    # DESC`` first (parent+shards share a snapshot, they tie), but
    # ``sj.snapshot_id = ?`` here already fixes the snapshot — the only
    # generation-versus-generation freshness that matters lives on
    # ``s.created_ts`` (constant), so job-freshness becomes a
    # tiebreak within one fanout generation, not the top-level rank.
    sql = """
        WITH within AS (
            SELECT sj.graph_node_id AS gnid,
                   sj.job_id AS job_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY sj.graph_node_id
                       ORDER BY CASE WHEN j.parent_job_id IS NULL THEN 0 ELSE 1 END,
                                j.created_ts DESC,
                                sj.job_id DESC
                   ) AS rn
            FROM snapshot_jobs sj
            JOIN jobs j ON j.job_id = sj.job_id
            WHERE sj.snapshot_id = ?
        )
        SELECT w.gnid, w.job_id, j.state, j.fail_reason,
               j.algorithm_name, j.algorithm_version, j.created_ts
        FROM within w
        JOIN jobs j ON j.job_id = w.job_id
        WHERE w.rn = 1
    """
    rows: list[tuple[Any, ...]] = []
    async with db.read() as conn, conn.execute(sql, (snapshot_id,)) as cur:
        rows = list(await cur.fetchall())

    snap_created_ts: float | None = None
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT created_ts FROM snapshots WHERE snapshot_id = ?", (snapshot_id,)
        ) as cur,
    ):
        r = await cur.fetchone()
        if r is not None:
            snap_created_ts = r[0]

    out: dict[str, dict[str, Any]] = {}
    handles_by_job = await book.list_by_jobs([row[1] for row in rows])
    specs_by_slot = {}
    for gnid, job_id, _, _, alg_name, alg_version, _ in rows:
        specs_by_slot[gnid] = _output_handle_specs(
            handles_by_job.get(job_id, ()),
            alg_name,
            alg_version,
            gnid,
            registry=registry,
            graph=graph,
            packs_by_key=packs_by_key,
        )
    facts_by_slot = await _snapshot_preview_facts(specs_by_slot, cache)
    for gnid, job_id, state, fail_reason, alg_name, alg_version, job_created_ts in rows:
        out[gnid] = {
            "job_id": job_id,
            "snapshot_id": snapshot_id,
            "snapshot_created_ts": snap_created_ts,
            "state": state,
            "fail_reason": fail_reason,
            "algorithm_name": alg_name,
            "algorithm_version": alg_version,
            "job_created_ts": job_created_ts,
            "output_handles": facts_by_slot[gnid],
        }
    return out


def frozen_parameter_pins(
    graph: WorkflowGraph, catalog: list[dict[str, Any]]
) -> dict[str, list[str]]:
    """Compute explicit and default parameter pins without mutating the input."""
    pins = {key: list(names) for key, names in graph.pinned_params.items()}
    packs = {package_key(pack["name"], pack["version"]): pack for pack in catalog}
    from hololab.constants import is_constant

    for node in graph.nodes:
        if is_constant(node):
            key = f"{node.algorithm_name}@{node.algorithm_version}"
            pins.setdefault(
                key, ["x", "y", "scale"] if node.operation == "constant-vec3-array" else ["items"]
            )
            continue
        if node.kind != "algorithm":
            continue
        key = f"{node.algorithm_name}@{node.algorithm_version}"
        if key not in pins:
            alias_pin = next(
                (
                    v
                    for k, v in pins.items()
                    if "@" in k
                    and package_key(*k.rsplit("@", 1))
                    == package_key(node.algorithm_name, node.algorithm_version)
                ),
                None,
            )
            if alias_pin is not None:
                pins[key] = list(alias_pin)
                continue
            params = packs.get(package_key(node.algorithm_name, node.algorithm_version), {}).get(
                "params", {}
            )
            defaults = [name for name, spec in params.items() if spec.get("pinned") is True]
            group = ("x", "y", "scale")
            if (
                package_key(node.algorithm_name, node.algorithm_version)
                == ("kiri/vec3-array-source", "0.1.0")
                and all(
                    params.get(name, {}).get("type") == "array"
                    and params[name].get("items") == "float"
                    for name in group
                )
                and any(name in defaults for name in group)
            ):
                defaults = [name for name in params if name in defaults or name in group]
            pins[key] = defaults
    return pins


def freeze_parameter_pins(graph: WorkflowGraph, catalog: list[dict[str, Any]]) -> WorkflowGraph:
    """Freeze defaults without mutating the editable draft or explicit overrides."""
    return graph.model_copy(
        update={"pinned_params": frozen_parameter_pins(graph, catalog)}, deep=True
    )
