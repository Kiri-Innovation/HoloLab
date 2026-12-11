"""Plan logical array operations without importing codecs or projecting data."""

from dataclasses import replace

from hololab.array_operation import ArrayOperation, LogicalArrayPlan
from hololab.package_identity import package_key


def compile_logical_arrays(graph, catalog, *, issues=None):
    """Bind logical array operations on a copy of the submitted recipe."""
    result = graph.model_copy(deep=True)
    plan_logical_arrays(result, catalog, issues)
    return result


def plan_logical_arrays(graph, catalog, issues=None):
    """Attach only bindings derived from the current trusted catalog."""
    from hololab.gateway.workflows import execution_topological_order

    entries = {package_key(p["name"], p["version"]): p for p in catalog}
    nodes = {node.id: node for node in graph.nodes}
    bindings = {}
    for node in graph.nodes:
        if node.model_extra is not None:
            node.model_extra.pop("logical_array", None)
    for node_id in execution_topological_order(graph):
        node = nodes[node_id]
        target = entries.get(package_key(node.algorithm_name, node.algorithm_version), {})
        raw = target.get("array_operation")
        if not raw or node.arrayed_toggle:
            continue
        operation = ArrayOperation.model_validate(raw)
        edges = [
            e for e in graph.edges if e.target == node.id and e.targetHandle == operation.input
        ]
        if len(edges) != 1:
            continue
        edge = edges[0]
        source = nodes[edge.source]
        inherited = bindings.get((source.id, edge.sourceHandle))
        source_pack = entries.get(package_key(source.algorithm_name, source.algorithm_version), {})
        try:
            plan = (
                inherited.model_copy(update={"operation": operation})
                if inherited
                else _source_plan(node, source, source_pack, edge.sourceHandle, operation)
            )
            if plan is None:
                continue
            if inherited and node.assigned_node_id:
                producer = entries[package_key(plan.source_name, plan.source_version)]
                local = producer.get("array_outputs_by_node", {}).get(node.assigned_node_id, {})
                if local.get(plan.source_port) != plan.binding.model_dump(mode="json"):
                    raise ValueError(
                        "operation node requires a matching source Type Pack installation"
                    )
            if operation.kind == "slice" and not plan.binding.access.sliceable:
                raise ValueError("source Type Pack does not support slices")
        except ValueError as exc:
            if issues is None:
                raise ValueError(f"edge {edge.id}: {exc}") from exc
            issues.append(
                dict(kind="invalid_edge", edge_id=edge.id, node_id=node.id, message=str(exc))
            )
            continue
        node.logical_array = plan.model_dump(mode="json")
        if operation.kind == "slice" or (
            operation.kind == "index"
            and plan.binding.access.element == plan.binding.type_ref
            and plan.output_storage == plan.input_storage
            and plan.output_tags == plan.input_tags
        ):
            bindings[node.id, operation.output] = plan


def _source_plan(target, source, pack, port, operation):
    output = pack.get("outputs", {}).get(port)
    if not output or output.get("arrayed") or (pack.get("arrayable") and source.arrayed_toggle):
        return None
    offers = {
        node_id: ports[port]
        for node_id, ports in pack.get("array_outputs_by_node", {}).items()
        if port in ports
    }
    if not offers:
        return None
    node_id = source.assigned_node_id or target.assigned_node_id
    if node_id:
        offer = offers.get(node_id)
        if offer is None:
            raise ValueError("source compute node does not offer the logical array Type Pack")
    else:
        offer = next(iter(offers.values()))
        if any(candidate != offer for candidate in offers.values()):
            raise ValueError("assign the source to disambiguate its Type Pack lock")
    if target.assigned_node_id and offers.get(target.assigned_node_id) != offer:
        raise ValueError("operation node requires a matching source Type Pack installation")
    hashes = {
        location["manifest_hash"]
        for host, locations in pack.get("locations_by_node", {}).items()
        if host in offers and host in {source.assigned_node_id, target.assigned_node_id}
        for location in locations
        if location["effective"]
    } or {pack["manifest_hash"]}
    if len(hashes) != 1:
        raise ValueError("source algorithm manifests differ across compute nodes")
    return LogicalArrayPlan.model_validate(
        dict(
            operation=operation,
            source_name=pack["name"],
            source_version=pack["version"],
            source_node_id=source.id,
            source_port=port,
            source_manifest_sha256=hashes.pop(),
            binding=offer,
            input_tags=output["tags"],
            input_storage=output.get("storage", "dir"),
        )
    )


def logical_port_view(node, pack):
    if pack is None or not (raw := getattr(node, "logical_array", None)):
        return pack
    try:
        plan = LogicalArrayPlan.model_validate(raw)
    except ValueError:
        return pack
    inp, out = plan.operation.input, plan.operation.output
    if inp not in pack.inputs or out not in pack.outputs:
        return pack
    return replace(
        pack,
        inputs={
            **pack.inputs,
            inp: replace(
                pack.inputs[inp],
                tags=tuple(plan.input_tags),
                arrayed=False,
                dim_labels=(),
                storage=plan.input_storage,
            ),
        },
        outputs={
            **pack.outputs,
            out: replace(
                pack.outputs[out],
                tags=tuple(plan.output_tags),
                arrayed=False,
                dim_labels=(),
                tags_from=None,
                dim_labels_from_input=None,
                dim_labels_drop_outer=0,
            ),
        },
    )


def verify_execution_offer(raw, session):
    """Recheck the exact codec installation after the scheduler picks a node."""
    plan = LogicalArrayPlan.model_validate(raw)
    if "logical-array-v1" not in session.intrinsics:
        raise ValueError("compute node needs logical array execution support")
    source_key = package_key(plan.source_name, plan.source_version)
    sources = [p for p in session.packs if package_key(p.name, p.version) == source_key]
    if len(sources) != 1 or sources[0].manifest_hash != plan.source_manifest_sha256:
        raise ValueError("compute node lacks the frozen source codec algorithm")
    if sources[0].array_outputs.get(plan.source_port) != plan.binding:
        raise ValueError("compute node lacks the frozen source Type Pack lock")
    return plan
