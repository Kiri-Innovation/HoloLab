"""Single authority for effective configuration, comparison, and freezing.

Catalog and node-normalized paths are explicit inputs. Executors consume the
result; they never fill defaults. Digests here are revisions, not package hashes.
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
import uuid
from functools import partial
from typing import Any, Literal

from anyio import to_thread
from pydantic import TypeAdapter

from hololab.gateway.parameter_comparison import (
    differing_parameters,
    parameter_comparison_batch,
    parameters_equal,
)
from hololab.gateway.workflows import GraphPosition, WorkflowGraph, frozen_parameter_pins
from hololab.inline_values import effective_inline
from hololab.logging import get_logger
from hololab.manifest.array_migration import migrate_array_params
from hololab.manifest.int64 import parse_int64
from hololab.manifest.schema import ParamSpec, ParamType
from hololab.package_identity import (
    canonical_name,
    offered_identity,
    package_key,
    same_package,
    validate_graph_identities,
)
from hololab.type_registry import type_read_batch

log = get_logger("gateway.prepare")

# Inventory reports carry probe bookkeeping and envelope metadata that may
# be absent from a fresh capability reply. Runtime is tracked separately in
# the catalog, and the inventory ID correlates evidence with a scan.
_ENVIRONMENT_REPORT_METADATA = frozenset(
    {
        "checked_at",
        "next_recheck_at",
        "stale",
        "cache_hit",
        "hardware_cache_hit",
        "fresh_fingerprint_validated",
        "runtime",
        "environment_inventory_id",
    }
)


_JSON_VALUE = TypeAdapter(Any)


def digest(value: Any) -> str:
    """Hash the JSON wire representation, not Python model instances.

    Catalogs normally arrive as dictionaries, but those dictionaries may
    contain Pydantic-native values such as ``HttpUrl`` from a manifest.  A
    JSON-mode dump converts those values recursively and makes the revision
    stable across the API, persistence, and wire boundaries.
    """
    try:
        encoded = json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError):
        json_value = _JSON_VALUE.dump_python(value, mode="json")
        encoded = json.dumps(
            json_value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
    return hashlib.sha256(encoded.encode()).hexdigest()


def graph_catalog_keys(graph: WorkflowGraph) -> set[tuple[str, str]]:
    """Collect distinct package keys referenced by nodes in ``graph``."""
    return {
        package_key(node.algorithm_name, node.algorithm_version)
        for node in graph.nodes
        if node.algorithm_name and node.algorithm_version
    }


def catalog_for_graph(registry, graph: WorkflowGraph) -> list[dict]:
    """Fetch only the catalog entries referenced by ``graph`` when supported."""
    try:
        return registry.catalog_json(keys=graph_catalog_keys(graph))
    except TypeError:
        return registry.catalog_json()


async def async_catalog_for_keys(registry, keys: set[tuple[str, str]]) -> list[dict]:
    """Load only ``keys`` from ``registry`` off the asyncio event loop."""
    projection = getattr(registry, "catalog_projection", None)
    if callable(projection):
        try:
            return await projection(keys=keys)
        except TypeError:
            pass
    try:
        return await to_thread.run_sync(partial(registry.catalog_json, keys=keys))
    except TypeError:
        return await to_thread.run_sync(registry.catalog_json)


async def async_catalog_for_graph(registry, graph: WorkflowGraph) -> list[dict]:
    """Load only the catalog entries referenced by ``graph`` off the event loop."""
    return await async_catalog_for_keys(registry, graph_catalog_keys(graph))


@type_read_batch
def context_revision(
    graph: WorkflowGraph,
    catalog: list[dict],
    *,
    compiled: bool = False,
) -> str:
    from hololab.gateway.logical_arrays import compile_logical_arrays

    if not compiled:
        stripped = graph.model_copy(
            update={
                "nodes": [node.model_copy(update={"code_identity": None}) for node in graph.nodes]
            }
        )
        graph = compile_logical_arrays(stripped, catalog)
    view_ids = {n.id for n in graph.nodes if n.kind in ("view", "comment")}
    recipe_nodes = [n for n in graph.nodes if n.id not in view_ids]
    devices = {n.id: n.assigned_node_id for n in recipe_nodes}
    default_position = GraphPosition().model_dump()
    data = graph.model_dump(exclude={"execution", "case_preview_nodes", "nodes", "edges"})
    data["variable_values"] = {}
    dumped_nodes = []
    for node in recipe_nodes:
        item = node.model_dump(exclude={"code_identity"})
        item["assigned_node_id"] = None
        item["position"] = default_position
        item["preview_open"] = None
        item["comment"] = None
        item["title"] = None
        item["algorithm_name"] = canonical_name(item.get("algorithm_name"))
        dumped_nodes.append(item)
    # File serialization and API reads can order graph residents differently.
    # Only topology/configuration changes invalidate a prepared execution.
    dumped_nodes.sort(key=lambda node: node["id"])
    dumped_edges = [
        edge.model_dump()
        for edge in graph.edges
        if edge.source not in view_ids and edge.target not in view_ids
    ]
    dumped_edges.sort(key=lambda edge: edge["id"])
    data["nodes"] = dumped_nodes
    data["edges"] = dumped_edges
    keys = {package_key(n.algorithm_name, n.algorithm_version) for n in recipe_nodes}
    packs = sorted(
        (p for p in catalog if package_key(p["name"], p["version"]) in keys),
        key=lambda p: package_key(p["name"], p["version"]),
    )
    revision_packs = []
    for pack in packs:
        entry = {**pack, "name": canonical_name(pack["name"])}
        if "environment_by_node" in entry:
            # Compare capability facts across inventory and RPC reports.
            # The frozen graph still retains the original, complete evidence.
            entry["environment_by_node"] = {
                node_id: {
                    key: value
                    for key, value in report.items()
                    if key not in _ENVIRONMENT_REPORT_METADATA
                }
                for node_id, report in entry["environment_by_node"].items()
            }
        revision_packs.append(entry)
    return digest([data, devices, revision_packs, graph.variable_values])


def _copy_json_value(value: Any) -> Any:
    if value is None or type(value) in (str, int, float, bool):
        return value
    if type(value) is list:
        return [_copy_json_value(item) for item in value]
    if type(value) is dict:
        return {k: _copy_json_value(v) for k, v in value.items()}
    return copy.deepcopy(value)


def effective_parameters(explicit: dict | None, pack: dict | None) -> dict:
    """Fill defaults; retain explicit values except unset optional paths."""
    defaults = {
        name: _copy_json_value(spec["default"])
        for name, spec in ((pack or {}).get("params") or {}).items()
        if isinstance(spec, dict) and "default" in spec
    }
    if explicit:
        for name, value in explicit.items():
            defaults[name] = _copy_json_value(value)
    # Missing optional paths stay absent; explicit nonempty paths still validate.
    for name, spec in ((pack or {}).get("params") or {}).items():
        if (
            isinstance(spec, dict)
            and spec.get("type") == "path"
            and spec.get("optional")
            and (
                defaults.get(name) is None
                or (isinstance(defaults.get(name), str) and not defaults[name].strip())
            )
        ):
            defaults.pop(name, None)
    return defaults


def decode_execution_integers(specs: dict, params: dict, *, display: bool) -> dict:
    decoded = dict(params)
    for key in params.keys() & specs.keys():
        raw_spec = specs[key]
        if isinstance(raw_spec, dict):
            spec_type = raw_spec.get("type")
            if spec_type != "int" and not (spec_type == "array" and raw_spec.get("items") == "int"):
                continue
            value = params[key]
            if value is None:
                continue
            try:
                if spec_type == "int":
                    decoded[key] = parse_int64(key, value)
                elif isinstance(value, list):
                    decoded[key] = [
                        parse_int64(f"{key}[{index}]", item) for index, item in enumerate(value)
                    ]
            except ValueError:
                if not display:
                    raise
            continue
        try:
            spec = ParamSpec.model_validate(raw_spec)
            decoded[key] = spec.decode_integer_value(key, params[key])
        except ValueError:
            if not display:
                raise
    return decoded


def validate_execution_parameters(specs: dict, params: dict, *, complete: bool = True) -> None:
    for key, raw in specs.items():
        spec = ParamSpec.model_validate(raw)
        value = spec.decode_integer_value(key, params.get(key))
        if complete and value is None:
            if spec.optional:
                continue
            raise ValueError(f"parameter {key!r}: required value is missing")
        spec.validate_enum_value(key, value)
        spec.validate_scalar_value(key, value)
        spec.validate_array_value(key, value)
        if not complete:
            continue
        if spec.type is ParamType.BOOL and type(value) is not bool:
            raise ValueError(f"parameter {key!r}: expected a boolean")
        if spec.type in (ParamType.STRING, ParamType.CODE) and not isinstance(value, str):
            raise ValueError(f"parameter {key!r}: expected a string")
        if spec.type is ParamType.LIST_STR and (
            not isinstance(value, list) or not all(isinstance(item, str) for item in value)
        ):
            raise ValueError(f"parameter {key!r}: expected a list of strings")
        if spec.type is ParamType.PATH and (
            not isinstance(value, str) or not value.strip() or "\0" in value
        ):
            raise ValueError(f"Parameter {key}: enter a nonempty path string")


def _variable_param_type_compatible(var_type: str, param_type: str | None) -> bool:
    if param_type is None:
        return False
    if var_type == param_type:
        return True
    return {var_type, param_type} == {"string", "code"}


@type_read_batch
def resolve_recipe(
    graph: WorkflowGraph,
    catalog: list[dict],
    normalized: dict[str, dict] | None = None,
    *,
    tolerate_parameter_errors: bool = False,
    parameter_mode: Literal["recipe", "run", "display"] = "recipe",
    required: set[str] | None = None,
    cached_if_selections: dict[str, dict[str, Any]] | None = None,
    evaluate_if_on_miss: bool = True,
) -> WorkflowGraph:
    """Pure resolver. Missing keys differ from explicit null/empty values.

    Canvas analysis projects defaults and bindings for comparison. Only
    run and recipe checks validate parameter values and binding declarations.
    """
    validate_graph_identities(graph)
    from hololab.constants import is_conditional, is_portal, is_portal_out
    from hololab.gateway.conditional import IF_CONDITION_PARAM, resolve_graph_routing
    from hololab.gateway.logical_arrays import compile_logical_arrays
    from hololab.gateway.portals import (
        PORTAL_IN_PORT,
        portal_out_reference_error,
        portal_source_id,
    )

    issues = []
    # Never trust client/version code identities here; strip before deep copy
    # inside compile_logical_arrays so multi-MB identity trees are not copied
    # only to be discarded immediately below.
    stripped = graph.model_copy(
        update={
            "execution": None,
            "nodes": [
                node.model_copy(update={"code_identity": None})
                if node.code_identity is not None
                else node
                for node in graph.nodes
            ],
        }
    )
    routing = resolve_graph_routing(
        stripped,
        cached_selections=cached_if_selections,
        evaluate_on_miss=evaluate_if_on_miss,
    )
    graph = compile_logical_arrays(
        stripped,
        catalog,
        issues=issues if tolerate_parameter_errors else None,
        routing=routing,
        required_nodes=required,
    )
    # Logical compilation already detached the entire graph. The resolver
    # reads its original fields to build evidence, so copy only the node shells.
    result = graph.model_copy(
        update={
            "nodes": [node.model_copy() for node in graph.nodes],
            "pinned_params": frozen_parameter_pins(graph, catalog),
        }
    )
    used = {package_key(n.algorithm_name, n.algorithm_version) for n in graph.nodes}
    selected_packs = [p for p in catalog if package_key(p["name"], p["version"]) in used]
    try:
        cloned_packs = json.loads(json.dumps(selected_packs)) if selected_packs else []
    except TypeError:
        cloned_packs = [copy.deepcopy(p) for p in selected_packs]
    packs = {package_key(p["name"], p["version"]): p for p in cloned_packs}
    sources, environment = {}, {}
    inline_values = {}

    def record_invalid_parameters(node_id: str, exc: ValueError) -> None:
        issues.append(
            {
                "node_id": node_id,
                "kind": "invalid_parameters",
                "message": f"参数不合法：{exc}",  # noqa: RUF001
            }
        )

    result_node_by_id = {n.id: n for n in result.nodes}
    for node in result.nodes:
        node.code_identity = None  # Never trust identities supplied by a draft client.
        if is_portal(node):
            if is_portal_out(node) and node.id in routing.active_nodes:
                has_consumer = any(
                    e.source == node.id and e.id not in routing.inactive_edges for e in graph.edges
                )
                ref_err = portal_out_reference_error(
                    node, result_node_by_id, require_bound=has_consumer
                )
                if ref_err:
                    issues.append({"node_id": node.id, "kind": "invalid_edge", "message": ref_err})
                elif has_consumer:
                    pid = portal_source_id(node)
                    in_edges = [
                        e
                        for e in graph.edges
                        if e.target == pid and e.targetHandle == PORTAL_IN_PORT
                    ]
                    if len(in_edges) != 1:
                        issues.append(
                            {
                                "node_id": node.id,
                                "kind": "invalid_edge",
                                "message": f"传送门入口 {pid!r} 未连接上游输入",
                            }
                        )
            continue
        if is_conditional(node):
            node.params = dict(node.params or {})
            sources[node.id] = {
                IF_CONDITION_PARAM: "workflow-variable"
                if IF_CONDITION_PARAM in (node.param_bindings or {})
                else "inline"
            }
            if IF_CONDITION_PARAM in (node.param_bindings or {}):
                var_name = node.param_bindings[IF_CONDITION_PARAM]
                decl = graph.variables.get(var_name)
                val = graph.variable_values.get(var_name, decl.default if decl else None)
                if isinstance(val, str):
                    node.params[IF_CONDITION_PARAM] = val
            if node.id in routing.active_nodes:
                decision = routing.decisions.get(node.id)
                check_if = parameter_mode != "display" and (required is None or node.id in required)
                if decision is not None and decision.status == "error":
                    err_msg = decision.error or "IF 条件表达式无效"
                    if check_if and not tolerate_parameter_errors:
                        raise ValueError(f"节点 {node.id}: {err_msg}")
                    issues.append(
                        {"node_id": node.id, "kind": "invalid_condition", "message": err_msg}
                    )
                elif decision is not None and decision.selected_port is not None:
                    selected_edges = [
                        e
                        for e in graph.edges
                        if e.target == node.id and e.targetHandle == decision.selected_port
                    ]
                    if not selected_edges:
                        err_msg = f"IF 节点选中分支 {decision.selected_port!r} 未连接输入"
                        if check_if and not tolerate_parameter_errors:
                            raise ValueError(f"节点 {node.id}: {err_msg}")
                        issues.append(
                            {"node_id": node.id, "kind": "unconnected_branch", "message": err_msg}
                        )
            continue
        if node.kind != "algorithm":
            continue
        node_active = node.id in routing.active_nodes
        node_explicitly_required = required is not None and node.id in required
        node_relevant = node_active or node_explicitly_required
        pack = packs.get(package_key(node.algorithm_name, node.algorithm_version))
        if pack is None:
            if node_relevant:
                issues.append({"node_id": node.id, "message": "Algorithm declaration unavailable"})
            continue
        expected = next(
            (
                d.get("hash")
                for d in graph.recipe_dependencies
                if package_key(d["name"], d["version"])
                == package_key(node.algorithm_name, node.algorithm_version)
            ),
            None,
        )
        actual = (pack.get("publication") or {}).get("code_sha256")
        check_params = (
            parameter_mode != "display"
            and node_relevant
            and (required is None or node.id in required)
        )
        if expected and actual and expected != actual:
            error = ValueError(f"节点 {node.id}: 包身份不匹配; 配方={expected}; 本地={actual}")
            if check_params and not tolerate_parameter_errors:
                raise error
            if check_params:
                record_invalid_parameters(node.id, error)
                continue
            if node_relevant:
                issues.append(
                    {"node_id": node.id, "kind": "package_identity", "message": str(error)}
                )
        specs = pack.get("params", {})
        try:
            explicit = migrate_array_params(
                node.algorithm_name, node.algorithm_version, node.params
            )
        except ValueError as exc:
            if check_params:
                if not tolerate_parameter_errors:
                    raise ValueError(f"节点 {node.id}: {exc}") from exc
                record_invalid_parameters(node.id, exc)
                continue
            # A malformed legacy encoding stays visible as saved on the draft.
            explicit = node.params
        node.params = effective_parameters(explicit, pack)
        sources[node.id] = {k: "inline" if k in explicit else "default" for k in node.params}
        environment[node.id] = [
            k
            for k, s in specs.items()
            if s.get("type") == "path" or (s.get("type") == "array" and s.get("items") == "path")
        ]
        try:
            if check_params:
                for key in node.local_params:
                    if specs.get(key, {}).get("type") == "path" and specs[key].get("optional"):
                        continue
                    if key not in node.param_bindings and explicit.get(key) in (None, ""):
                        raise ValueError(f"参数 {key} 需要本地值 (配方未携带绝对路径)")
            for parameter, variable in node.param_bindings.items():
                declaration = graph.variables.get(variable)
                value = graph.variable_values.get(
                    variable, declaration.default if declaration else None
                )
                if check_params:
                    prefix = f"参数 {parameter}: 变量 {variable}"
                    if declaration is None:
                        raise ValueError(f"{prefix} 未声明 (可能已删除)")
                    spec = specs.get(parameter)
                    if spec is None or not _variable_param_type_compatible(
                        declaration.type, spec.get("type")
                    ):
                        raise ValueError(
                            f"{prefix} 类型不匹配: 声明 {declaration.type}, 参数 {(spec or {}).get('type', '不存在')}"
                        )
                    if value is None or (declaration.type == "path" and value == ""):
                        raise ValueError(f"{prefix} 未提供值")
                    if declaration.type == "int":
                        try:
                            value = parse_int64(prefix, value)
                        except ValueError as exc:
                            raise ValueError(f"{prefix} 值类型错误: 需要 signed int64") from exc
                    valid = {
                        "path": isinstance(value, str),
                        "string": isinstance(value, str),
                        "code": isinstance(value, str),
                        "bool": type(value) is bool,
                        "int": type(value) is int,
                        "float": type(value) in (int, float),
                    }[declaration.type]
                    if not valid:
                        raise ValueError(
                            f"{prefix} 值类型错误: 需要 {declaration.type}, 当前 {type(value).__name__}"
                        )
                if declaration and declaration.type == "float" and type(value) in (int, float):
                    try:
                        value = float(value)
                    except OverflowError as exc:
                        if check_params:
                            raise ValueError(
                                f"参数 {parameter}: 变量 {variable} 超出浮点数范围"
                            ) from exc
                node.params[parameter] = copy.deepcopy(value)
                sources[node.id][parameter] = "workflow-variable"
            node.params = decode_execution_integers(specs, node.params, display=not check_params)
            if check_params:
                validate_execution_parameters(specs, node.params, complete=parameter_mode == "run")
        except ValueError as exc:
            if not tolerate_parameter_errors:
                raise ValueError(f"节点 {node.id}: {exc}") from exc
            record_invalid_parameters(node.id, exc)
            continue
        if normalized is not None and node.id in normalized:
            node.params = copy.deepcopy(normalized[node.id])
        try:
            inputs = effective_inline(node, result, pack)
        except ValueError as exc:
            if check_params:
                if not tolerate_parameter_errors:
                    raise
                record_invalid_parameters(node.id, exc)
            continue
        node.port_values = {port: value[1]["value"] for port, value in inputs.items()}
        inline_values[node.id] = inputs
    result.execution = {
        "version": 1,
        "parameter_inline_values": {
            n.id: copy.deepcopy(n.params) for n in graph.nodes if n.param_bindings
        },
        "variable_values": copy.deepcopy(graph.variable_values),
        "resolved_variables": {
            name: copy.deepcopy(graph.variable_values.get(name, declaration.default))
            for name, declaration in graph.variables.items()
        },
        "conditional_routing": routing.to_dict(),
        "revision": context_revision(graph, catalog, compiled=True),
        "inline_values": inline_values,
        "sources": sources,
        "environment_params": environment,
        "issues": issues,
        "packs": list(packs.values()),
    }
    return result


def semantic_node(node) -> dict:
    data = node.model_dump(
        include={
            "id",
            "kind",
            "operation",
            "assembly",
            "algorithm_name",
            "algorithm_version",
            "params",
            "port_values",
            "assigned_node_id",
            "device",
            "arrayed_toggle",
            "parallelism",
        }
    )

    data["algorithm_name"] = canonical_name(data.get("algorithm_name"))
    return data


@parameter_comparison_batch()
def changed_nodes(current: WorkflowGraph, frozen: WorkflowGraph) -> set[str]:
    from hololab.constants import is_conditional, is_portal
    from hololab.gateway.conditional import is_unselected_if_input_edge, resolve_graph_routing
    from hololab.gateway.portals import semantic_incoming_edge_tuple

    cur_routing = resolve_graph_routing(current, use_frozen=True)
    old_routing = resolve_graph_routing(frozen, use_frozen=True)
    previous = {
        n.id: n for n in frozen.nodes if n.kind not in ("view", "comment") and not is_portal(n)
    }
    current_nodes = {
        n.id: n for n in current.nodes if n.kind not in ("view", "comment") and not is_portal(n)
    }
    changed = set(previous) ^ set(current_nodes)

    def incoming(graph, routing):
        node_map = {n.id: n for n in graph.nodes}
        result = {}
        for edge in graph.edges:
            if is_unselected_if_input_edge(graph, routing, edge, node_by_id=node_map):
                continue
            target = node_map.get(edge.target)
            if target is None or is_portal(target):
                continue
            result.setdefault(edge.target, []).append(
                semantic_incoming_edge_tuple(graph, edge, node_by_id=node_map)
            )
        return {nid: sorted(edges) for nid, edges in result.items()}

    current_inputs = incoming(current, cur_routing)
    previous_inputs = incoming(frozen, old_routing)

    for nid, node in current_nodes.items():
        old = previous.get(nid)
        if is_conditional(node):
            cur_dec = cur_routing.decisions.get(nid)
            old_dec = (
                old_routing.decisions.get(nid) if old is not None and is_conditional(old) else None
            )
            cur_sig = (
                (cur_dec.status, cur_dec.selected_port, cur_dec.resolved_source)
                if cur_dec is not None
                else None
            )
            old_sig = (
                (old_dec.status, old_dec.selected_port, old_dec.resolved_source)
                if old_dec is not None
                else None
            )
            if (
                old is None
                or not is_conditional(old)
                or cur_sig != old_sig
                or current_inputs.get(nid) != previous_inputs.get(nid)
            ):
                changed.add(nid)
            continue
        current_value = semantic_node(node)
        old_value = semantic_node(old) if old is not None else None
        current_value["params"] = comparison_params(current, node, frozen, old)
        # Automatic placement is execution evidence, not a draft edit. A load
        # change must not invalidate usable upstream results or fork a pipeline.
        if all(
            (g.execution or {}).get("device_bindings", {}).get("routing", {}).get(nid)
            == "automatic"
            for g in (current, frozen)
        ):
            current_value.pop("assigned_node_id", None)
            if old_value is not None:
                old_value.pop("assigned_node_id", None)
        current_params = current_value.pop("params")
        old_params = old_value.pop("params") if old_value is not None else {}
        if (
            old is None
            or not parameters_equal(current, node, frozen, old, current_params, old_params)
            or digest(current_value) != digest(old_value)
            or current_inputs.get(nid) != previous_inputs.get(nid)
        ):
            changed.add(nid)
    return changed


def comparison_params(current: WorkflowGraph, node, frozen: WorkflowGraph, old) -> dict:
    """Reuse recorded path normalization for an unchanged draft value."""
    execution = current.execution or {}
    if (
        not execution.get("display_projection")
        or old is None
        or not same_package(
            node.algorithm_name, node.algorithm_version, old.algorithm_name, old.algorithm_version
        )
    ):
        return node.params
    requested = (
        (frozen.execution or {}).get("requested_nodes", {}).get(node.id, {}).get("params", {})
    )
    return {
        **node.params,
        **{
            key: old.params[key]
            for key in execution.get("environment_params", {}).get(node.id, ())
            if key in requested
            and key in node.params
            and key in old.params
            and node.params[key] == requested[key]
        },
    }


async def normalize_node_paths(app, node) -> dict:
    from hololab.gateway.app import _await_node_reply
    from hololab.protocol.messages import PrepareParamsReq

    session = app.state.registry.get_session(node.assigned_node_id)
    if session is None:
        raise ValueError("select an online execution node")
    name, version = offered_identity(session.packs, node.algorithm_name, node.algorithm_version)
    req_id = str(uuid.uuid4())
    reply = await _await_node_reply(
        app,
        session,
        "prepare_params_req",
        PrepareParamsReq(
            req_id=req_id, algorithm_name=name, algorithm_version=version, params=node.params
        ),
        req_id,
        pending_key="pending_parameter_preparations",
    )
    if reply.get("error"):
        raise ValueError(reply["error"])
    return reply["params"]


async def validate_frozen_rerun_parameters(app, frozen: WorkflowGraph, required: set[str]) -> None:
    """Check the requested frozen jobs without replacing any recorded values."""
    from fastapi import HTTPException

    packs = {
        package_key(pack["name"], pack["version"]): pack
        for pack in (frozen.execution or {}).get("packs", [])
    }
    for node in frozen.nodes:
        if node.kind != "algorithm" or node.id not in required:
            continue
        specs = packs.get(package_key(node.algorithm_name, node.algorithm_version), {}).get(
            "params", {}
        )
        try:
            validate_execution_parameters(specs, node.params)
            if any(
                spec["type"] == "path" or (spec["type"] == "array" and spec.get("items") == "path")
                for spec in specs.values()
            ):
                await normalize_node_paths(app, node)
        except (ValueError, TimeoutError, ConnectionError, HTTPException) as exc:
            raise HTTPException(
                422, detail=f"节点 {node.id}: {getattr(exc, 'detail', str(exc))}"
            ) from exc


async def prepare_execution(
    app,
    graph: WorkflowGraph,
    *,
    required: set[str] | None = None,
    strict: bool = True,
    for_display: bool = False,
    workflow_id: str | None = None,
    timing_id: str | None = None,
    display_catalog: list[dict] | None = None,
    preloaded_catalog: list[dict] | None = None,
    preverified_code_identities: dict[tuple[str, str | None, str | None, str | None], dict]
    | None = None,
    cached_if_selections: dict[str, dict[str, Any]] | None = None,
    evaluate_if_on_miss: bool = True,
) -> WorkflowGraph:
    """Prepare a run, or project canvas evidence without execution checks."""
    from fastapi import HTTPException

    started = time.monotonic()
    spans: dict[str, float] = {}
    validate_graph_identities(graph)
    # The registry builds fresh dictionaries; resolve_recipe independently
    # freezes only the declarations used by this graph (including providers).
    catalog = (
        display_catalog
        if for_display and display_catalog is not None
        else preloaded_catalog
        if preloaded_catalog is not None
        else await async_catalog_for_graph(app.state.registry, graph)
    )
    result = await to_thread.run_sync(
        partial(
            resolve_recipe,
            graph,
            catalog,
            tolerate_parameter_errors=not strict,
            parameter_mode="display" if for_display else "run",
            required=required,
            cached_if_selections=cached_if_selections,
            evaluate_if_on_miss=evaluate_if_on_miss,
        )
    )
    spans["resolve_recipe"] = time.monotonic() - started
    from hololab.gateway.conditional import RoutingPlan

    routing = RoutingPlan.from_dict(result.execution["conditional_routing"])
    if required is None:
        required = {
            n.id
            for n in result.nodes
            if n.kind not in ("view", "comment") and n.id in routing.active_nodes
        }
    else:
        required = set(required)
    invalid_nodes = {
        issue["node_id"]
        for issue in result.execution["issues"]
        if issue.get("kind") in ("invalid_parameters", "invalid_condition", "unconnected_branch")
    }
    # Whole-workflow preflight collects value errors for the run dialog.
    # Invalid nodes do not need any remote checks.
    required = required - invalid_nodes
    from hololab.gateway.capabilities import check_workflow, enforce_workflow
    from hololab.gateway.device_bindings import resolve_devices

    # Keep requests before device/path normalization for single-node Continue.
    result.execution["requested_nodes"] = {n.id: semantic_node(n) for n in result.nodes}
    devices = await resolve_devices(
        app,
        result,
        workflow_id=workflow_id,
        required=required,
        probe=not for_display,
        strict=strict,
    )
    result.execution["device_bindings"] = {
        key: value for key, value in devices.items() if key not in ("reports", "issues", "bindings")
    }
    result.execution["issues"].extend(devices["issues"])
    required = required - {issue["node_id"] for issue in devices["issues"]}

    if for_display:
        result.execution["display_projection"] = True
        return result

    result.execution["environment_checks"] = {
        **devices["reports"],
        **await check_workflow(
            app, result, required=required - set(devices["reports"]), fresh=True
        ),
    }
    spans["environment_checks"] = time.monotonic() - started - sum(spans.values())
    blocked = {
        nid
        for nid, report in result.execution["environment_checks"].items()
        if report["status"] in ("missing", "unknown")
    }
    required = required - blocked
    for node in result.nodes:
        if node.kind != "algorithm" or node.id not in required:
            continue
        paths = result.execution["environment_params"].get(node.id, [])
        if not paths:
            continue
        try:
            node.params = await normalize_node_paths(app, node)
        except (ValueError, TimeoutError, ConnectionError, HTTPException) as exc:
            message = f"节点 {node.id}: {getattr(exc, 'detail', str(exc))}"
            if strict:
                raise ValueError(message) from exc
            result.execution["issues"].append(
                {"kind": "prepare_params", "node_id": node.id, "message": message}
            )
            blocked.add(node.id)
    spans["prepare_params"] = time.monotonic() - started - sum(spans.values())
    if strict:
        enforce_workflow(result.execution["environment_checks"])
        # Capture immutable code evidence for the revision checked at submit.
        code_identity_started = time.monotonic()
        await capture_code_identities(
            app, result, required=required, preverified=preverified_code_identities
        )
        spans["code_identity"] = time.monotonic() - code_identity_started
        result.execution["code_identity_prepared"] = True
    result.execution["prepared_nodes"] = sorted(required - blocked)
    log.info(
        "prepare profile",
        **({"prepare_id": timing_id} if timing_id else {}),
        graph_node_ids=sorted(required),
        strict=strict,
        total_s=round(time.monotonic() - started, 4),
        **{f"{name}_s": round(value, 4) for name, value in spans.items()},
    )
    return result


def resolve_verified_historical_pack_handle(
    node,
    *,
    definition_node=None,
    job_code_identity_json: str | None = None,
) -> tuple[str, Any]:
    """Resolve a read-only ``PackHandle`` for a lineage-verified upstream node.

    Returns ``(status, handle)`` where ``status`` is one of:
    - ``"ok"``: verified historical ``PackHandle`` recovered.
    - ``"invalid"``: recorded historical evidence was tampered, mismatched, or
      malformed — caller MUST fail closed without falling back to any other
      source or to a live catalog pack.
    - ``"absent"``: no verified historical manifest or ``code_sha256``-bound
      frozen ``interface_snapshot`` was recorded.

    Strictly fail-closed:
    - Requires a real recorded ``sha256`` in ``job_code_identities`` for the
      verified same-Case completed job.
    - When ``definition_node`` records a frozen ``code_identity.sha256``, the
      job's recorded ``sha256`` MUST match it.
    - Prefers identity-bound ``code_identity.manifest.normalized`` (from the
      job's own identity record first, then from ``definition_node`` when its
      ``sha256`` matches ``job_sha``), strictly requiring a non-empty
      ``manifest.sha256 == canonical(normalized)`` plus canonical package
      name/version. Any invalid/tampered ``manifest`` block immediately fails
      closed with ``("invalid", None)`` and NEVER falls through.
    - Falls back only to a checksum-verified frozen
      ``definition_node.interface_snapshot`` (never mutable draft
      ``node.interface_snapshot``) whose ``code_sha256`` cryptographically
      matches ``job_sha``.
    - Never guesses from a newer live catalog version.
    """
    from hololab.content_scope import canonical
    from hololab.gateway.case_lineage import parse_code_identity_sha256
    from hololab.gateway.workflows import pack_handle_from_declaration

    if node is None or node.kind != "algorithm":
        return ("absent", None)
    if definition_node is not None and not same_package(
        definition_node.algorithm_name,
        definition_node.algorithm_version,
        node.algorithm_name,
        node.algorithm_version,
    ):
        return ("invalid", None)

    def_ci = None
    def_sha: str | None = None
    if definition_node is not None and definition_node.code_identity is not None:
        if not isinstance(definition_node.code_identity, dict):
            return ("invalid", None)
        def_ci = definition_node.code_identity
        raw_def_sha = def_ci.get("sha256")
        if raw_def_sha is not None:
            if not isinstance(raw_def_sha, str) or not raw_def_sha:
                return ("invalid", None)
            def_sha = raw_def_sha

    job_sha = parse_code_identity_sha256(job_code_identity_json)
    if not job_sha:
        if job_code_identity_json is not None or def_sha is not None:
            return ("invalid", None)
        return ("absent", None)
    if def_sha is not None and job_sha != def_sha:
        return ("invalid", None)

    try:
        parsed = json.loads(job_code_identity_json) if job_code_identity_json else None
    except (TypeError, ValueError):
        return ("invalid", None)
    if not isinstance(parsed, dict):
        return ("invalid", None)
    job_record = parsed

    def _validate_manifest_record(record: dict | None) -> tuple[str, Any]:
        if record is None or "manifest" not in record or record["manifest"] is None:
            return ("absent", None)
        if record.get("sha256") != job_sha:
            return ("invalid", None)
        manifest_block = record["manifest"]
        if not isinstance(manifest_block, dict):
            return ("invalid", None)
        normalized = manifest_block.get("normalized")
        if not isinstance(normalized, dict):
            return ("invalid", None)
        manifest_sha = manifest_block.get("sha256")
        if (
            not isinstance(manifest_sha, str)
            or not manifest_sha
            or canonical(normalized) != manifest_sha
        ):
            return ("invalid", None)
        if canonical_name(normalized.get("name")) != canonical_name(node.algorithm_name):
            return ("invalid", None)
        if "version" in normalized and normalized["version"] != node.algorithm_version:
            return ("invalid", None)
        handle = pack_handle_from_declaration(normalized)
        if handle is None:
            return ("invalid", None)
        return ("ok", handle)

    # 1. Job-recorded code_identity.manifest (fail-closed immediately if present & invalid).
    status, handle = _validate_manifest_record(job_record)
    if status != "absent":
        return (status, handle)

    # 2. Frozen definition_node.code_identity.manifest (fail-closed immediately if present & invalid).
    if def_ci is not None:
        if def_sha == job_sha:
            status, handle = _validate_manifest_record(def_ci)
            if status != "absent":
                return (status, handle)
        elif def_ci.get("manifest") is not None:
            return ("invalid", None)

    # 3. Fallback ONLY to frozen definition_node.interface_snapshot (never mutable draft node)
    #    AND strictly bound to job_sha via contract["code_sha256"] == job_sha.
    evidence = (
        getattr(definition_node, "interface_snapshot", None)
        if definition_node is not None
        else None
    )
    if evidence is None:
        return ("absent", None)
    if not isinstance(evidence, dict) or evidence.get("schemaVersion") != 1:
        return ("invalid", None)
    raw = evidence.get("declaration_json")
    if not isinstance(raw, str) or hashlib.sha256(raw.encode()).hexdigest() != evidence.get(
        "sha256"
    ):
        return ("invalid", None)
    try:
        contract = json.loads(raw)
    except (TypeError, ValueError):
        return ("invalid", None)
    if (
        not isinstance(contract, dict)
        or not same_package(
            contract.get("name"),
            contract.get("version"),
            node.algorithm_name,
            node.algorithm_version,
        )
        or not isinstance(contract.get("arrayable"), bool)
        or not isinstance(contract.get("inputs"), dict)
        or not isinstance(contract.get("outputs"), dict)
    ):
        return ("invalid", None)
    snap_code_sha = contract.get("code_sha256")
    if snap_code_sha is None:
        return ("absent", None)
    if not isinstance(snap_code_sha, str) or snap_code_sha != job_sha:
        return ("invalid", None)
    handle = pack_handle_from_declaration(contract)
    if handle is None:
        return ("invalid", None)
    return ("ok", handle)


def extract_verified_historical_pack_handle(
    node,
    *,
    definition_node=None,
    job_code_identity_json: str | None = None,
):
    """Recover a read-only ``PackHandle`` for a lineage-verified upstream node."""
    _, handle = resolve_verified_historical_pack_handle(
        node,
        definition_node=definition_node,
        job_code_identity_json=job_code_identity_json,
    )
    return handle


def validate_prepared_graph(
    registry,
    prepared: WorkflowGraph,
    *,
    target_node_id: str | None = None,
    historical_node_packs: dict[str, Any] | None = None,
    blocked_live_nodes: set[str] | None = None,
) -> None:
    from fastapi import HTTPException

    from hololab.gateway.workflows import (
        ValidationIssue,
        issues_to_json,
        packs_by_key_from_catalog,
        validate_snapshot,
    )

    # Build validation inputs from the already-frozen execution packs when
    # available, falling back to the live catalog for callers without them.
    catalog_entries = (prepared.execution or {}).get("packs")
    if catalog_entries is None:
        catalog_entries = catalog_for_graph(registry, prepared)
    packs_by_key = packs_by_key_from_catalog(catalog_entries)
    online_node_ids = {s.node_id for s in registry.all_sessions()}
    packs_offered_by_node: dict[str, set[tuple[str, str]]] = {}
    for session in registry.all_sessions():
        packs_offered_by_node[session.node_id] = {(p.name, p.version) for p in session.packs}

    issues = validate_snapshot(
        prepared,
        packs_by_key=packs_by_key,
        online_node_ids=online_node_ids,
        packs_offered_by_node=packs_offered_by_node,
        target_node_id=target_node_id,
        historical_node_packs=historical_node_packs if target_node_id is not None else None,
        blocked_live_nodes=blocked_live_nodes if target_node_id is not None else None,
    )
    from hololab.gateway.conditional import resolve_graph_routing

    routing = resolve_graph_routing(prepared, use_frozen=True)
    for node in prepared.nodes:
        if target_node_id is not None:
            if node.id != target_node_id:
                continue
        elif node.id in routing.inactive_nodes:
            continue
        if node.kind == "intrinsic" and node.operation == "array-assemble":
            session = registry.get_session(node.assigned_node_id)
            if session is not None and node.operation not in session.intrinsics:
                issues.append(
                    ValidationIssue(
                        where=f"node:{node.id}",
                        message="compute node must be upgraded to support array-assemble",
                    )
                )
    if issues:
        raise HTTPException(status_code=422, detail={"issues": issues_to_json(issues)})


async def submitted_execution(
    app,
    workflow_id: str,
    graph: WorkflowGraph,
    *,
    required: set[str] | None = None,
    token: str | None = None,
) -> WorkflowGraph:
    """Consume a prepared revision, or prepare a legacy API submission once."""
    from fastapi import HTTPException

    from hololab.gateway.submission import preparation_token

    token = token or preparation_token.get()
    if token:
        async with app.state.db.read() as conn:
            rows = await conn.execute_fetchall(
                "SELECT revision,graph_json FROM execution_preparations WHERE token=? AND workflow_id=?",
                (token, workflow_id),
            )
        row = rows[0] if rows else None
        if row is None or row[0] != context_revision(
            graph, catalog_for_graph(app.state.registry, graph)
        ):
            raise HTTPException(
                status_code=409,
                detail="Preparation is stale; prepare the current configuration again",
            )
        prepared = WorkflowGraph.model_validate_json(row[1])
        from hololab.gateway.capabilities import enforce_workflow

        try:
            enforce_workflow(
                {
                    nid: report
                    for nid, report in prepared.execution.get("environment_checks", {}).items()
                    if required is None or nid in required
                }
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        from hololab.gateway.conditional import resolve_graph_routing

        prepared_routing = resolve_graph_routing(prepared, use_frozen=True)
        needed = (
            required
            if required is not None
            else {
                n.id
                for n in graph.nodes
                if n.kind not in ("view", "comment") and n.id in prepared_routing.active_nodes
            }
        )
        if not needed.issubset(set(prepared.execution.get("prepared_nodes", []))):
            errors = [
                issue["message"]
                for issue in prepared.execution.get("issues", [])
                if issue.get("node_id") in needed
                and issue.get("kind")
                in (
                    "invalid_parameters",
                    "prepare_params",
                    "invalid_condition",
                    "unconnected_branch",
                )
            ]
            if errors:
                raise HTTPException(status_code=422, detail="\n".join(errors))
            raise HTTPException(
                status_code=409, detail="Preparation does not cover requested nodes"
            )
    else:
        try:
            prepared = await prepare_execution(
                app, graph, required=required, workflow_id=workflow_id
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    from hololab.gateway.device_bindings import verify_device_revision

    await verify_device_revision(app, workflow_id, prepared.execution)
    latest = await app.state.workflows.get_legacy_draft(workflow_id)
    if latest is None or prepared.execution["revision"] != context_revision(
        latest.graph, catalog_for_graph(app.state.registry, latest.graph)
    ):
        raise HTTPException(status_code=409, detail="Configuration changed during preparation")
    # Tokens issued by current servers already contain immutable code evidence.
    # Retain the capture for legacy/no-token callers so this is a rolling
    # upgrade rather than a trust boundary change.
    if not prepared.execution.get("code_identity_prepared"):
        try:
            await capture_code_identities(app, prepared, required=required)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    prepared.execution["draft_updated_ts"] = latest.updated_ts
    return prepared


async def historical_execution(app, snapshot, *, for_selection=False) -> WorkflowGraph:
    """Project frozen evidence. Selection callers only inspect their private read."""
    source = snapshot.graph
    if source.execution:
        # Older snapshots included packs unused by the frozen recipe.
        used = {package_key(n.algorithm_name, n.algorithm_version) for n in source.nodes}
        evidence = {
            **source.execution,
            "packs": [
                pack
                for pack in source.execution.get("packs", [])
                if package_key(pack["name"], pack["version"]) in used
            ],
        }
        evidence.pop("draft_updated_ts", None)
        graph = source.model_copy(update={"execution": evidence})
        # Dispatch and rerun can modify their frozen execution copy. Selection
        # can reuse the graph and nested evidence just hydrated for that read.
        return graph if for_selection else graph.model_copy(deep=True)
    graph = source.model_copy(update={"execution": None}).model_copy(deep=True)
    recorded = {}
    for node in graph.nodes:
        jid = await app.state.snapshot_jobs.get_job_at(snapshot.snapshot_id, node.id)
        job = await app.state.jobs_store.get(jid) if jid else None
        if job:
            node.params = copy.deepcopy(job.params)
            recorded[node.id] = jid
    graph.execution = {
        "version": 1,
        "legacy": True,
        "recorded_jobs": recorded,
        "packs": copy.deepcopy(app.state.registry.catalog_json()),
    }
    return graph


@parameter_comparison_batch()
def configuration_diff(current: WorkflowGraph, baseline: WorkflowGraph | None) -> list[dict]:
    """Human-readable differences of the very same effective values used by execution."""
    from hololab.constants import is_portal
    from hololab.gateway.portals import semantic_incoming_edge_tuple

    before = (
        {n.id: n for n in baseline.nodes if n.kind not in ("view", "comment") and not is_portal(n)}
        if baseline
        else {}
    )
    after = {
        n.id: n for n in current.nodes if n.kind not in ("view", "comment") and not is_portal(n)
    }
    items = []

    def add(text):
        items.append({"description": text})

    def value(mapping, key):
        return (
            json.dumps(mapping[key], ensure_ascii=False, sort_keys=True)
            if key in mapping
            else "(未设置)"
        )

    labels = {
        "assigned_node_id": "执行节点",
        "device": "逻辑设备",
        "algorithm_name": "算法",
        "algorithm_version": "版本",
        "arrayed_toggle": "Fan-out",
        "parallelism": "并行执行数",
        "assembly": "数组组装",
        "operation": "内建操作",
        "kind": "节点类型",
    }
    for nid in sorted(before.keys() | after.keys()):
        if nid not in before:
            add(f"新增节点: {after[nid].algorithm_name or nid}")
            continue
        if nid not in after:
            add(f"删除节点: {before[nid].algorithm_name or nid}")
            continue
        old, new = semantic_node(before[nid]), semantic_node(after[nid])
        new["params"] = comparison_params(current, after[nid], baseline, before[nid])
        label = after[nid].algorithm_name or nid
        for key, title in labels.items():
            if old.get(key) != new.get(key):
                add(f"节点 {label} {title}: {value(old, key)} → {value(new, key)}")
        for field, title in (("params", "参数"), ("port_values", "内联输入")):
            a, b = old.get(field, {}), new.get(field, {})
            changed_keys = (
                differing_parameters(current, after[nid], baseline, before[nid], b, a)
                if field == "params"
                else {key for key in a.keys() | b.keys() if value(a, key) != value(b, key)}
            )
            for key in sorted(changed_keys):
                add(f"节点 {label} {title} {key}: {value(a, key)} → {value(b, key)}")

    def edges(graph):
        node_map = {n.id: n for n in graph.nodes}
        ids = {n.id for n in graph.nodes if n.kind not in ("view", "comment") and not is_portal(n)}
        resolved = set()
        for e in graph.edges:
            if e.target not in ids:
                continue
            src_id, src_port, tgt_port = semantic_incoming_edge_tuple(graph, e, node_by_id=node_map)
            if src_id in ids or src_id.startswith("__unresolved_portal__:"):
                resolved.add((src_id, src_port, e.target, tgt_port))
        return resolved

    old_edges, new_edges = edges(baseline) if baseline else set(), edges(current)
    for title, changes in (
        ("新增连线", new_edges - old_edges),
        ("断开连线", old_edges - new_edges),
    ):
        for source, source_port, target, target_port in sorted(changes):
            add(f"{title}: {source}.{source_port} → {target}.{target_port}")
    return items


def _finalize_analysis(
    prepared: WorkflowGraph,
    baseline: WorkflowGraph | None,
    jobs: list[dict],
    *,
    case_scoped: bool = False,
) -> dict:
    """Pure CPU post-processing for ``analyze_execution`` (runs off event loop)."""
    from hololab.constants import is_conditional, is_constant, is_portal
    from hololab.gateway.conditional import resolve_graph_routing
    from hololab.gateway.portals import portal_virtual_links
    from hololab.gateway.workflows import topological_order

    routing = resolve_graph_routing(prepared, use_frozen=True)
    latest = {}
    for job in sorted(jobs, key=lambda j: j.get("created_ts", 0)):
        if not job.get("parent_job_id") and job.get("graph_node_id"):
            latest[job["graph_node_id"]] = job
    baseline_node_ids = (
        {n.id for n in baseline.nodes if n.kind not in ("view", "comment") and not is_portal(n)}
        if baseline
        else set()
    )
    changed = (
        changed_nodes(prepared, baseline)
        if baseline
        else {
            n.id for n in prepared.nodes if n.kind not in ("view", "comment") and not is_portal(n)
        }
    )
    # Inactive nodes never trigger downstream staleness.
    changed = changed - routing.inactive_nodes
    children: dict[str, list[str]] = {}
    for edge in prepared.edges:
        if edge.id in routing.inactive_edges:
            continue
        children.setdefault(edge.source, []).append(edge.target)
    for src_id, dst_id in portal_virtual_links(prepared):
        if src_id not in routing.inactive_nodes and dst_id not in routing.inactive_nodes:
            children.setdefault(src_id, []).append(dst_id)

    def mark_downstream(target_set: set[str], seeds) -> None:
        stack = list(seeds)
        seen: set[str] = set()
        while stack:
            current = stack.pop()
            for child in children.get(current, ()):
                if child not in seen:
                    seen.add(child)
                    target_set.add(child)
                    stack.append(child)

    dirty = set(changed)
    mark_downstream(dirty, changed)
    invalid_edges = {}
    package_issues = {}
    condition_issues = {}
    branch_issues = {}
    for issue in prepared.execution["issues"]:
        if issue.get("kind") == "package_identity":
            package_issues[issue["node_id"]] = issue["message"]
        if issue.get("kind") == "invalid_edge":
            invalid_edges.setdefault(issue["node_id"], []).append(issue["message"])
        if issue.get("kind") == "invalid_condition":
            condition_issues[issue["node_id"]] = issue["message"]
        if issue.get("kind") == "unconnected_branch":
            branch_issues[issue["node_id"]] = issue["message"]
    states, diffs = {}, configuration_diff(prepared, baseline) if baseline else []
    for node in prepared.nodes:
        if node.kind in ("view", "comment") or is_constant(node):
            continue
        if node.id in routing.inactive_nodes:
            states[node.id] = None
            continue
        if is_portal(node):
            if errors := invalid_edges.get(node.id):
                states[node.id] = {
                    "kind": "invalid_edge",
                    "title": "; ".join(errors),
                    "changeReasons": errors,
                }
                mark_downstream(dirty, (node.id,))
            else:
                states[node.id] = None
            continue
        if is_conditional(node):
            if error := condition_issues.get(node.id):
                states[node.id] = {"kind": "invalid_params", "title": error}
                mark_downstream(dirty, (node.id,))
            elif error := branch_issues.get(node.id):
                states[node.id] = {"kind": "invalid_edge", "title": error}
                mark_downstream(dirty, (node.id,))
            else:
                states[node.id] = None
            continue
        if error := package_issues.get(node.id):
            states[node.id] = {"kind": "package_identity", "title": error}
            mark_downstream(dirty, (node.id,))
            continue
        if errors := invalid_edges.get(node.id):
            states[node.id] = {
                "kind": "invalid_edge",
                "title": "输入连线无法解析：" + "; ".join(errors),  # noqa: RUF001
                "changeReasons": errors,
            }
            mark_downstream(dirty, (node.id,))
            continue
        job = latest.get(node.id)
        # Legacy canvas_jobs already filtered out nodes invalidated by draft edits.
        # Case-scoped analysis inspects the Case's raw snapshot jobs directly so
        # changed downstream nodes stay self_dirty while unaffected upstream stays clean.
        if job and not case_scoped:
            changed.discard(node.id)
            dirty.discard(node.id)
        reasons = []
        if node.id in changed and (job is not None or node.id in baseline_node_ids):
            reasons.append("有效配置与上次运行不同")
        if job and job["state"] in ("pending", "assigned", "running", "orphaned"):
            mismatch = node.id in changed or not same_package(
                job.get("algorithm_name"),
                job.get("algorithm_version"),
                node.algorithm_name,
                node.algorithm_version,
            )
            states[node.id] = (
                {
                    "kind": "inflight_old_params",
                    "title": "运行中的任务使用已冻结的旧配置",
                    "changeReasons": reasons or ["实际参数与当前配置不同"],
                }
                if mismatch
                else None
            )
        elif reasons or not job or job["state"] != "done":
            states[node.id] = {
                "kind": "self_dirty",
                "title": reasons[0] if reasons else "尚无成功运行结果",
                "changeReasons": reasons,
            }
            mark_downstream(dirty, (node.id,))
        else:
            states[node.id] = None
    for nid in topological_order(prepared):
        if nid in routing.inactive_nodes:
            continue
        if nid in states and states[nid] is None and nid in dirty:
            states[nid] = {
                "kind": "upstream_dirty",
                "title": "上游输入已变化; 本节点结果基于旧输入",
            }
    return {
        "revision": prepared.execution["revision"],
        "graph": prepared.model_dump(),
        "staleness": states,
        "canvas_jobs": jobs,
        "diff": diffs,
        "environment_params": prepared.execution["environment_params"],
        "issues": prepared.execution["issues"],
        "routing": routing.to_dict(),
    }


async def analyze_execution(
    app,
    workflow_id: str,
    graph: WorkflowGraph,
    *,
    display_only: bool = False,
    display_catalog: list[dict] | None = None,
    case_id: str | None = None,
) -> dict:
    """Authoritative effective values and staleness for one editing revision."""

    async def latest_snapshot_id() -> str | None:
        if case_id is None:
            return await app.state.snapshot_jobs.get_latest_snapshot_for_workflow(workflow_id)
        return await app.state.snapshot_jobs.get_latest_snapshot_for_workflow(
            workflow_id, case_id=case_id
        )

    cached_if_selections: dict[str, dict[str, Any]] | None = None
    evaluate_if_on_miss = True
    if case_id is not None and any(
        n.kind == "intrinsic" and n.operation == "if" for n in graph.nodes
    ):
        from hololab.gateway.if_selection_cache import load_case_if_selections

        async with app.state.db.read() as conn:
            cached_if_selections = await load_case_if_selections(conn, workflow_id, case_id)
        evaluate_if_on_miss = False

    prepared = await prepare_execution(
        app,
        graph,
        strict=False,
        for_display=True,
        workflow_id=workflow_id,
        display_catalog=display_catalog,
        cached_if_selections=cached_if_selections,
        evaluate_if_on_miss=evaluate_if_on_miss,
    )
    sid = await latest_snapshot_id()
    snapshot = await app.state.workflows.get_snapshot(sid, for_display=True) if sid else None
    baseline = await historical_execution(app, snapshot, for_selection=True) if snapshot else None
    from hololab.gateway.canvas_jobs import canvas_jobs

    evidence_sid = await latest_snapshot_id()
    baseline_jobs = (
        await app.state.jobs_store.list_by_snapshot(evidence_sid) if evidence_sid else []
    )
    if case_id is not None:
        jobs = [
            {**job, "snapshot_id": evidence_sid, "historical_only": False} for job in baseline_jobs
        ]
    else:
        jobs = await canvas_jobs(app, workflow_id, prepared, for_display=True)
        # Carry branch evidence with the selected jobs. The browser's dispatch id
        # can lag behind (another tab ran) or lead (analysis is still in flight).
        # A reused job may belong to both snapshots: compare membership, not origin.
        baseline_ids = {job["job_id"] for job in baseline_jobs}
        jobs = [
            {**job, "historical_only": bool(evidence_sid and job["job_id"] not in baseline_ids)}
            for job in jobs
        ]
    return await to_thread.run_sync(
        partial(_finalize_analysis, prepared, baseline, jobs, case_scoped=case_id is not None)
    )


async def capture_code_identities(
    app,
    graph: WorkflowGraph,
    *,
    required=None,
    preverified: dict[tuple[str, str | None, str | None, str | None], dict] | None = None,
) -> None:
    """Submission-only RPC. Frozen historical graphs bypass this function."""
    from hololab.gateway.app import _await_node_reply
    from hololab.protocol.messages import CodeIdentityReq

    for node in graph.nodes:
        if node.kind != "algorithm" or (required is not None and node.id not in required):
            continue
        session = app.state.registry.get_session(node.assigned_node_id)
        if session is None:
            raise ValueError(f"{node.id}: execution node unavailable")
        from hololab.gateway.capabilities import require_check_support

        require_check_support(session, node)
        expected = next(
            (
                d.get("hash")
                for d in graph.recipe_dependencies
                if package_key(d["name"], d["version"])
                == package_key(node.algorithm_name, node.algorithm_version)
            ),
            None,
        )
        if preverified is not None and getattr(session, "content_identity", False):
            reuse_key = (
                node.id,
                node.assigned_node_id,
                node.algorithm_name,
                node.algorithm_version,
            )
            verified = preverified.get(reuse_key)
            if verified and (not expected or verified.get("sha256") == expected):
                offered_identity(session.packs, node.algorithm_name, node.algorithm_version)
                node.code_identity = {
                    **copy.deepcopy(verified),
                    "effective_params": copy.deepcopy(node.params),
                }
                continue
        if not getattr(session, "content_identity", False):
            if expected:
                raise ValueError(
                    f"节点 {node.id}: 节点不能校验配方声明的代码身份 {expected}; 请升级节点"
                )
            entry = next(
                (
                    p
                    for p in app.state.registry.catalog_json()
                    if package_key(p["name"], p["version"])
                    == package_key(node.algorithm_name, node.algorithm_version)
                ),
                {},
            )
            if entry.get("root", ".") != "." or entry.get("cold"):
                raise ValueError("Compute node must be upgraded for root/cold content identity")
            node.code_identity = (
                None  # Legacy packages/nodes remain runnable, explicitly unverified.
            )
            continue
        name, version = offered_identity(session.packs, node.algorithm_name, node.algorithm_version)
        req_id = str(uuid.uuid4())
        started = time.monotonic()
        response = await _await_node_reply(
            app,
            session,
            "code_identity_req",
            CodeIdentityReq(req_id=req_id, algorithm_name=name, algorithm_version=version),
            req_id,
            pending_key="pending_code_identities",
            timeout_s=300,
        )
        log.info(
            "code identity profile",
            graph_node_id=node.id,
            compute_node_id=node.assigned_node_id,
            rpc_s=round(time.monotonic() - started, 4),
        )
        if response.get("error") or not response.get("record"):
            raise ValueError(response.get("error") or "Missing content identity response")
        node.code_identity = copy.deepcopy(response["record"])
        if expected and node.code_identity.get("sha256") != expected:
            raise ValueError(
                f"节点 {node.id}: 包身份不匹配; 配方={expected}; 本地={node.code_identity.get('sha256')}"
            )
        node.code_identity["effective_params"] = copy.deepcopy(node.params)


def snapshot_code_evidence(graph: WorkflowGraph) -> dict:
    """Read frozen evidence only. Never fill missing identities from today's catalog."""
    return {
        node.id: {
            "status": "recorded" if node.code_identity else "unrecorded",
            "code_identity": copy.deepcopy(node.code_identity),
            "effective_params": copy.deepcopy(node.params),
        }
        for node in graph.nodes
        if node.kind == "algorithm"
    }


def snapshot_variable_evidence(graph: WorkflowGraph) -> dict | None:
    """Frozen evidence only; never resolve using the current draft or declarations."""
    execution = graph.execution or {}
    if not graph.variables and not graph.variable_values:
        return None
    if "resolved_variables" not in execution:
        return {"status": "unrecorded", "local_values": copy.deepcopy(graph.variable_values)}
    return {
        "status": "recorded",
        "declarations": {name: spec.model_dump() for name, spec in graph.variables.items()},
        "local_values": copy.deepcopy(execution["variable_values"]),
        "resolved_values": copy.deepcopy(execution["resolved_variables"]),
        "parameter_bindings": {
            n.id: copy.deepcopy(n.param_bindings) for n in graph.nodes if n.param_bindings
        },
    }


def merge_continuation(
    frozen: WorkflowGraph, prepared: WorkflowGraph, protected: set[str]
) -> WorkflowGraph:
    """Refresh only unexecuted regions; retain recorded node preparation verbatim."""
    result = prepared.model_copy(deep=True)
    old_nodes = {n.id: n for n in frozen.nodes}
    result.nodes = [
        old_nodes[n.id].model_copy(deep=True) if n.id in protected else n for n in result.nodes
    ]
    before, after = frozen.execution or {}, result.execution
    for key in (
        "sources",
        "environment_params",
        "inline_values",
        "parameter_inline_values",
        "requested_nodes",
        "environment_checks",
    ):
        for nid in protected:
            if nid in before.get(key, {}):
                after.setdefault(key, {})[nid] = copy.deepcopy(before[key][nid])
    after["prepared_nodes"] = sorted(
        (set(before.get("prepared_nodes", [])) & protected) | set(after.get("prepared_nodes", []))
    )
    # Keep full per-submission evidence (catalog/checks/variables/revision), so
    # later preparation never overwrites an earlier execution's environment.
    prior = {k: v for k, v in before.items() if k != "continuation_evidence"}
    after["continuation_evidence"] = copy.deepcopy(before.get("continuation_evidence", [prior]))
    after["continuation_evidence"].append(copy.deepcopy(prepared.execution))
    return result
