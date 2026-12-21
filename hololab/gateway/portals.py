# ruff: noqa: RUF001
"""Wire Portal intrinsics (portal-in / portal-out) — zero-copy 1-to-N wire relays.

A Portal lets an output port feed a ``portal-in`` node whose real graph node ID
is referenced by zero, one, or many independent ``portal-out`` nodes placed
anywhere on the canvas without drawing long cross-canvas edges.

Semantics:
- Equivalent to direct wiring: never dispatches a Job, never copies artifacts,
  and never requires a compute device or execution environment.
- Preserves the upstream Handle, tag set, arrayed cardinality, and axis labels.
- Rewiring between direct wires and equivalent portals, or renaming a portal-in
  node ID without changing the underlying upstream producer/port, must not
  invalidate cached computation or mark downstream nodes stale.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

from hololab.constants import is_portal, is_portal_in, is_portal_out

PORTAL_IN_OPERATION = "portal-in"
PORTAL_OUT_OPERATION = "portal-out"
PORTAL_IN_ALGORITHM_NAME = "@builtin/portal-in"
PORTAL_OUT_ALGORITHM_NAME = "@builtin/portal-out"
PORTAL_ALGORITHM_VERSION = "1"
PORTAL_IN_PORT = "in"
PORTAL_OUT_PORT = "out"
PORTAL_ID_PARAM = "portal_id"

MAX_PORTAL_NODE_ID_LENGTH = 128

_resolving_portal: ContextVar[frozenset[str]] = ContextVar("portal_resolving", default=frozenset())


def portal_source_id(node: Any) -> str | None:
    """Return the referenced ``portal-in`` real node ID for a ``portal-out`` node."""
    if not is_portal_out(node):
        return None
    raw = (getattr(node, "params", None) or {}).get(PORTAL_ID_PARAM)
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    return cleaned if cleaned else None


def validate_portal_node_id(node_id: str) -> str | None:
    """Validate a candidate real node ID for a portal-in node; return error or None."""
    if not isinstance(node_id, str) or not node_id:
        return "节点 ID 不能为空"
    if node_id != node_id.strip() or any(ch.isspace() for ch in node_id):
        return "节点 ID 不能包含空格或空白字符"
    if "/" in node_id:
        return "节点 ID 不能包含 '/'"
    if len(node_id) > MAX_PORTAL_NODE_ID_LENGTH:
        return f"节点 ID 过长（上限 {MAX_PORTAL_NODE_ID_LENGTH} 字符）"
    return None


def portal_virtual_links(
    graph: Any,
    *,
    node_by_id: dict[str, Any] | None = None,
) -> list[tuple[str, str]]:
    """Return implicit ``(portal_in_id, portal_out_id)`` dependency edges in ``graph``."""
    nodes = node_by_id if node_by_id is not None else {n.id: n for n in graph.nodes}
    links: list[tuple[str, str]] = []
    for node in graph.nodes:
        if not is_portal_out(node):
            continue
        src_id = portal_source_id(node)
        if not src_id:
            continue
        src_node = nodes.get(src_id)
        if src_node is not None and is_portal_in(src_node):
            links.append((src_id, node.id))
    return links


def portal_outputs_for_input(graph: Any, portal_in_id: str) -> list[str]:
    """Return IDs of all ``portal-out`` nodes currently referencing ``portal_in_id``."""
    return [n.id for n in graph.nodes if is_portal_out(n) and portal_source_id(n) == portal_in_id]


def portal_out_reference_error(
    node: Any,
    node_by_id: dict[str, Any],
    *,
    require_bound: bool = False,
) -> str | None:
    """Return an error description if ``portal-out`` has a broken/invalid reference."""
    if not is_portal_out(node):
        return None
    raw = (getattr(node, "params", None) or {}).get(PORTAL_ID_PARAM)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return "传送门出口未选择入口节点" if require_bound else None
    if not isinstance(raw, str):
        return "传送门出口引用的入口节点 ID 必须为字符串"
    src_id = raw.strip()
    target = node_by_id.get(src_id)
    if target is None:
        return f"传送门出口引用的入口节点 {src_id!r} 不存在"
    if not is_portal_in(target):
        return f"传送门出口引用的节点 {src_id!r} 不是传送门入口"
    return None


def resolve_through_portals(
    graph: Any,
    source_node_id: str,
    source_port: str,
    *,
    node_by_id: dict[str, Any] | None = None,
) -> tuple[str, str] | None:
    """Follow a wire backwards through any chain of portals (stopping at non-portal nodes).

    Unlike :func:`hololab.gateway.conditional.resolve_effective_source`, this stops
    at IF nodes so callers comparing portal-rewired graphs against direct graphs
    treat ``A -> p_in ~> p_out -> B`` as identical to ``A -> B`` while preserving
    IF node boundaries for IF-aware checks.
    """
    nodes = node_by_id if node_by_id is not None else {n.id: n for n in graph.nodes}
    cur_node_id = source_node_id
    cur_port = source_port
    visited: set[str] = set()
    while True:
        node = nodes.get(cur_node_id)
        if node is None:
            return None
        if is_portal_out(node):
            if cur_port != PORTAL_OUT_PORT:
                return None
            if cur_node_id in visited:
                return None
            visited.add(cur_node_id)
            src_portal_id = portal_source_id(node)
            if not src_portal_id:
                return None
            src_portal = nodes.get(src_portal_id)
            if src_portal is None or not is_portal_in(src_portal):
                return None
            cur_node_id = src_portal_id
            cur_port = PORTAL_IN_PORT
            continue
        if is_portal_in(node):
            if cur_node_id in visited:
                return None
            visited.add(cur_node_id)
            matching = [
                e
                for e in graph.edges
                if e.target == cur_node_id and e.targetHandle == PORTAL_IN_PORT
            ]
            if len(matching) != 1:
                return None
            cur_node_id = matching[0].source
            cur_port = matching[0].sourceHandle
            continue
        return cur_node_id, cur_port


def semantic_incoming_edge_tuple(
    graph: Any,
    edge: Any,
    *,
    node_by_id: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    """Normalize an incoming edge to a non-portal node by resolving through portals.

    If the portal chain resolves to a concrete upstream ``(node_id, port)``, return
    ``(node_id, port, edge.targetHandle)`` so equivalent direct vs portal wiring
    and portal-in ID renames compare equal. If the portal chain is broken or
    disconnected, return a distinct sentinel tuple so breaking a wire invalidates
    downstream consumers.
    """
    nodes = node_by_id if node_by_id is not None else {n.id: n for n in graph.nodes}
    src_node = nodes.get(edge.source)
    if src_node is not None and is_portal(src_node):
        resolved = resolve_through_portals(graph, edge.source, edge.sourceHandle, node_by_id=nodes)
        if resolved is not None:
            return (resolved[0], resolved[1], edge.targetHandle)
        return (f"__unresolved_portal__:{edge.source}", edge.sourceHandle, edge.targetHandle)
    return (edge.source, edge.sourceHandle, edge.targetHandle)


def resolve_portal_port_types(
    node: Any,
    graph: Any,
    node_by_id: dict[str, Any],
    packs_by_key: dict[tuple[str, str], Any],
):
    """Resolve PortTypeIR for ``portal-in`` and ``portal-out`` nodes."""
    from hololab.gateway.array_assemble import legacy, port_view
    from hololab.gateway.port_type_ir import (
        Declaration,
        ObjectType,
        PortTypeIR,
        PortTypes,
        UnknownType,
        unknown_runtime,
        views_from_aggregate,
    )
    from hololab.gateway.workflows import resolved_port_types

    def _port_ir(val, *, decl_tags=None, decl_arrayed=False, decl_dims=None):
        f = legacy(val)
        return PortTypeIR(
            declaration=Declaration(
                tags=decl_tags if decl_tags is not None else (f["tags"] or ["any"]),
                arrayed=decl_arrayed if decl_tags is not None else f["arrayed"],
                dim_labels=decl_dims if decl_tags is not None else f["dim_labels"],
            ),
            views=views_from_aggregate(val, "none"),
            runtime=unknown_runtime(),
        )

    any_type = ObjectType(tags=["any"])
    if is_portal_in(node):
        return (
            PortTypes(
                inputs={
                    PORTAL_IN_PORT: _port_ir(
                        any_type, decl_tags=["any"], decl_arrayed=False, decl_dims=[]
                    )
                },
                outputs={},
            ),
            {},
        )

    # portal-out: resolve through portal chain with cycle guard.
    active = _resolving_portal.get()
    if node.id in active:
        out_type: Any = UnknownType(reason="portal-cycle")
        return PortTypes(inputs={}, outputs={PORTAL_OUT_PORT: _port_ir(out_type)}), {
            PORTAL_OUT_PORT: legacy(out_type)
        }

    token = _resolving_portal.set(active | {node.id})
    try:
        src_portal_id = portal_source_id(node)
        if not src_portal_id:
            out_type = UnknownType(reason="unbound-portal-out")
        else:
            src_portal = node_by_id.get(src_portal_id)
            if src_portal is None or not is_portal_in(src_portal):
                out_type = UnknownType(reason="invalid-portal-ref")
            else:
                resolved = resolve_through_portals(
                    graph, node.id, PORTAL_OUT_PORT, node_by_id=node_by_id
                )
                if resolved is None:
                    # Distinguish cycle vs unconnected portal-in.
                    matching = [
                        e
                        for e in graph.edges
                        if e.target == src_portal_id and e.targetHandle == PORTAL_IN_PORT
                    ]
                    if len(matching) != 1:
                        out_type = UnknownType(reason="unconnected-portal-in")
                    else:
                        out_type = UnknownType(reason="portal-cycle")
                else:
                    up_id, up_port = resolved
                    up_node = node_by_id.get(up_id)
                    up_pack = port_view(up_node, packs_by_key) if up_node is not None else None
                    if up_node is None or up_pack is None or up_port not in up_pack.outputs:
                        out_type = UnknownType(reason="unresolvable-portal-source")
                    else:
                        up_types, _ = resolved_port_types(
                            up_node, up_pack, graph, node_by_id, packs_by_key
                        )
                        out_type = up_types.outputs[up_port].views.aggregate
    finally:
        _resolving_portal.reset(token)

    out_legacy = legacy(out_type)
    return (
        PortTypes(inputs={}, outputs={PORTAL_OUT_PORT: _port_ir(out_type)}),
        {PORTAL_OUT_PORT: out_legacy},
    )


def describe_portal_node(
    node: Any,
    graph: Any,
    *,
    routing: Any | None = None,
    node_by_id: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build read-only ``portal`` summary attached on GET responses for agents and UI."""
    from hololab.gateway.conditional import resolve_effective_source, resolve_graph_routing

    nodes = node_by_id if node_by_id is not None else {n.id: n for n in graph.nodes}
    plan = routing if routing is not None else resolve_graph_routing(graph, use_frozen=True)

    if is_portal_in(node):
        incoming = [
            e for e in graph.edges if e.target == node.id and e.targetHandle == PORTAL_IN_PORT
        ]
        resolved = (
            resolve_effective_source(graph, plan, incoming[0].source, incoming[0].sourceHandle)
            if len(incoming) == 1
            else None
        )
        return {
            "role": "in",
            "outputs": portal_outputs_for_input(graph, node.id),
            "connected": len(incoming) == 1,
            "resolved_source": {"node_id": resolved[0], "port": resolved[1]}
            if resolved is not None
            else None,
            "active": node.id in plan.active_nodes,
        }

    src_portal_id = portal_source_id(node)
    err = portal_out_reference_error(node, nodes, require_bound=False)
    resolved = (
        resolve_effective_source(graph, plan, node.id, PORTAL_OUT_PORT)
        if err is None and src_portal_id is not None
        else None
    )
    return {
        "role": "out",
        "portal_id": src_portal_id,
        "valid": err is None and src_portal_id is not None,
        "error": err,
        "resolved_source": {"node_id": resolved[0], "port": resolved[1]}
        if resolved is not None
        else None,
        "active": node.id in plan.active_nodes,
    }


def rename_portal_in(graph: Any, old_id: str, new_id: str) -> Any:
    """Atomically rename a ``portal-in`` node's real ID in a draft graph copy.

    Updates the portal-in node's ``id``, all incident edges, and all ``portal-out``
    nodes whose ``params['portal_id']`` references ``old_id``. Validates format and
    uniqueness against every existing node ID in ``graph``.
    """
    err = validate_portal_node_id(new_id)
    if err:
        raise ValueError(err)
    node_by_id = {n.id: n for n in graph.nodes}
    target = node_by_id.get(old_id)
    if target is None:
        raise ValueError(f"节点 {old_id!r} 不存在")
    if not is_portal_in(target):
        raise ValueError(f"节点 {old_id!r} 不是传送门入口")
    if new_id == old_id:
        return graph.model_copy(deep=True)
    if new_id in node_by_id:
        raise ValueError(f"节点 ID {new_id!r} 已存在，不能冲突")

    updated = graph.model_copy(deep=True)
    for node in updated.nodes:
        if node.id == old_id:
            node.id = new_id
        elif is_portal_out(node) and portal_source_id(node) == old_id:
            node.params = {**(node.params or {}), PORTAL_ID_PARAM: new_id}
    for edge in updated.edges:
        if edge.source == old_id:
            edge.source = new_id
        if edge.target == old_id:
            edge.target = new_id
    if updated.case_preview_nodes:
        updated.case_preview_nodes = {
            role: (new_id if nid == old_id else nid)
            for role, nid in updated.case_preview_nodes.items()
        }
    return updated
