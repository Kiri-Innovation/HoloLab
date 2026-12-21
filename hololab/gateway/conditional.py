# ruff: noqa: RUF001
"""Safe conditional routing (IF intrinsic) evaluated before scheduling.

Only IF nodes interpret condition strings. Evaluation uses a strict whitelist
AST interpreter with explicit length, depth, node-count, and step bounds,
short-circuit boolean/comparison/ternary evaluation, and strict ``bool`` typing.
``eval`` and ``exec`` are never used.
"""

from __future__ import annotations

import ast
import copy
import math
from collections import defaultdict, deque
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Literal

from hololab.manifest.int64 import parse_int64

IF_OPERATION = "if"
IF_ALGORITHM_NAME = "@builtin/if"
IF_ALGORITHM_VERSION = "1"
IF_TRUE_PORT = "true"
IF_FALSE_PORT = "false"
IF_OUT_PORT = "out"
IF_CONDITION_PARAM = "condition"

MAX_CONDITION_LENGTH = 1024
MAX_AST_DEPTH = 32
MAX_AST_NODES = 128
MAX_EVAL_OPS = 128
MAX_CONTAINER_ITEMS = 64
MAX_STRING_RESULT_LENGTH = 4096


class ConditionError(ValueError):
    """Raised when an IF condition is malformed, unsafe, or non-boolean."""


def is_conditional(node: Any) -> bool:
    return (
        getattr(node, "kind", None) == "intrinsic"
        and getattr(node, "operation", None) == IF_OPERATION
    )


def _check_ast_whitelist(tree: ast.AST) -> list[str]:
    referenced: set[str] = set()
    node_count = 0

    def walk(node: ast.AST, depth: int) -> None:
        nonlocal node_count
        node_count += 1
        if node_count > MAX_AST_NODES:
            raise ConditionError(f"条件表达式节点过多（上限 {MAX_AST_NODES}）")
        if depth > MAX_AST_DEPTH:
            raise ConditionError(f"条件表达式嵌套过深（上限 {MAX_AST_DEPTH}）")

        if isinstance(node, ast.Expression):
            walk(node.body, depth + 1)
            return

        if isinstance(node, ast.Constant):
            val = node.value
            if type(val) not in (bool, int, float, str, type(None)):
                raise ConditionError(f"条件表达式不支持常量类型: {type(val).__name__}")
            if isinstance(val, float) and not math.isfinite(val):
                raise ConditionError("条件表达式不支持 NaN 或无穷大浮点数")
            return

        if isinstance(node, ast.Name):
            if not isinstance(node.ctx, ast.Load):
                raise ConditionError("条件表达式仅支持读取工作流变量")
            if node.id.startswith("__"):
                raise ConditionError(f"条件表达式不允许访问保留标识符: {node.id!r}")
            referenced.add(node.id)
            return

        if isinstance(node, ast.BoolOp):
            if not isinstance(node.op, (ast.And, ast.Or)):
                raise ConditionError(f"条件表达式不支持逻辑运算符: {type(node.op).__name__}")
            for item in node.values:
                walk(item, depth + 1)
            return

        if isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, (ast.Not, ast.UAdd, ast.USub)):
                raise ConditionError(f"条件表达式不支持一元运算符: {type(node.op).__name__}")
            walk(node.operand, depth + 1)
            return

        if isinstance(node, ast.BinOp):
            if not isinstance(
                node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod)
            ):
                raise ConditionError(
                    f"条件表达式不支持二元运算符: {type(node.op).__name__}（禁止幂运算与位运算）"
                )
            walk(node.left, depth + 1)
            walk(node.right, depth + 1)
            return

        if isinstance(node, ast.Compare):
            for op in node.ops:
                if not isinstance(
                    op,
                    (
                        ast.Eq,
                        ast.NotEq,
                        ast.Lt,
                        ast.LtE,
                        ast.Gt,
                        ast.GtE,
                        ast.Is,
                        ast.IsNot,
                        ast.In,
                        ast.NotIn,
                    ),
                ):
                    raise ConditionError(f"条件表达式不支持比较运算符: {type(op).__name__}")
            walk(node.left, depth + 1)
            for comp in node.comparators:
                walk(comp, depth + 1)
            return

        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            if isinstance(node, (ast.Tuple, ast.List)) and not isinstance(node.ctx, ast.Load):
                raise ConditionError("条件表达式仅支持只读容器字面量")
            if len(node.elts) > MAX_CONTAINER_ITEMS:
                raise ConditionError(f"条件表达式容器元素过多（上限 {MAX_CONTAINER_ITEMS}）")
            for elt in node.elts:
                walk(elt, depth + 1)
            return

        if isinstance(node, ast.IfExp):
            walk(node.test, depth + 1)
            walk(node.body, depth + 1)
            walk(node.orelse, depth + 1)
            return

        if isinstance(node, ast.Call):
            raise ConditionError("条件表达式禁止函数调用（禁用 eval/exec 及任意调用）")
        if isinstance(node, ast.Attribute):
            raise ConditionError("条件表达式禁止属性访问")
        if isinstance(node, ast.Subscript):
            raise ConditionError("条件表达式禁止下标索引访问")
        raise ConditionError(f"条件表达式不允许使用语法结构: {type(node).__name__}")

    walk(tree, 0)
    return sorted(referenced)


def parse_condition_ast(expr: str) -> tuple[ast.Expression, list[str]]:
    """Parse and validate a condition string against the AST whitelist."""
    if not isinstance(expr, str):
        raise ConditionError(f"IF 条件必须为字符串，实际得到 {type(expr).__name__}")
    if len(expr) > MAX_CONDITION_LENGTH:
        raise ConditionError(
            f"条件表达式过长（{len(expr)} 字符，上限 {MAX_CONDITION_LENGTH} 字符）"
        )
    if not expr.strip():
        raise ConditionError("IF 条件表达式不能为空")
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        line = exc.lineno or 1
        col = exc.offset or 1
        raise ConditionError(f"条件语法错误（第 {line} 行第 {col} 列）：{exc.msg}") from exc
    if not isinstance(tree, ast.Expression):
        raise ConditionError("IF 条件必须为单个 Python 表达式")
    referenced = _check_ast_whitelist(tree)
    return tree, referenced


def extract_condition_variables(expr: str) -> list[str]:
    """Return sorted workflow variable IDs referenced by ``expr``."""
    _, referenced = parse_condition_ast(expr)
    return referenced


def evaluate_condition(
    expr: str,
    variables: dict[str, Any],
    *,
    declared_variables: set[str] | None = None,
) -> tuple[bool, list[str]]:
    """Safely evaluate ``expr`` using a strict AST whitelist.

    Returns ``(result_bool, referenced_variable_names)``.
    """
    tree, referenced = parse_condition_ast(expr)
    ops = 0

    def step() -> None:
        nonlocal ops
        ops += 1
        if ops > MAX_EVAL_OPS:
            raise ConditionError(f"条件表达式运算步数超限（上限 {MAX_EVAL_OPS}）")

    def require_bool(value: Any, context: str) -> bool:
        if type(value) is not bool:
            raise ConditionError(
                f"{context}必须为严格 bool（True/False），实际得到 {type(value).__name__}: {value!r}"
            )
        return value

    def eval_node(node: ast.AST) -> Any:
        step()
        if isinstance(node, ast.Expression):
            return eval_node(node.body)

        if isinstance(node, ast.Constant):
            return node.value

        if isinstance(node, ast.Name):
            if declared_variables is not None:
                if node.id not in declared_variables:
                    raise ConditionError(f"未声明的工作流变量: {node.id!r}")
            elif node.id not in variables:
                raise ConditionError(f"未声明的工作流变量: {node.id!r}")
            return variables.get(node.id)

        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                for item in node.values:
                    val = require_bool(eval_node(item), "逻辑运算 'and' 的操作数")
                    if val is False:
                        return False
                return True
            if isinstance(node.op, ast.Or):
                for item in node.values:
                    val = require_bool(eval_node(item), "逻辑运算 'or' 的操作数")
                    if val is True:
                        return True
                return False

        if isinstance(node, ast.UnaryOp):
            operand = eval_node(node.operand)
            if isinstance(node.op, ast.Not):
                return not require_bool(operand, "逻辑非 'not' 的操作数")
            if type(operand) not in (int, float):
                raise ConditionError(
                    f"一元数值运算不支持类型 {type(operand).__name__}（禁止对 bool 使用符号运算）"
                )
            return +operand if isinstance(node.op, ast.UAdd) else -operand

        if isinstance(node, ast.IfExp):
            cond = require_bool(eval_node(node.test), "三元表达式条件")
            return eval_node(node.body) if cond else eval_node(node.orelse)

        if isinstance(node, ast.BinOp):
            left = eval_node(node.left)
            right = eval_node(node.right)
            if type(left) is bool or type(right) is bool:
                raise ConditionError("条件表达式禁止对 bool 执行算术运算")
            if isinstance(node.op, ast.Add):
                if isinstance(left, str) and isinstance(right, str):
                    if len(left) + len(right) > MAX_STRING_RESULT_LENGTH:
                        raise ConditionError(
                            f"字符串拼接结果过长（上限 {MAX_STRING_RESULT_LENGTH} 字符）"
                        )
                    return left + right
                if type(left) in (int, float) and type(right) in (int, float):
                    out = left + right
                else:
                    raise ConditionError(
                        f"无法对 {type(left).__name__} 与 {type(right).__name__} 执行加法"
                    )
            else:
                if type(left) not in (int, float) or type(right) not in (int, float):
                    raise ConditionError(
                        f"算术运算仅支持数值类型，实际得到 {type(left).__name__} 与 {type(right).__name__}"
                    )
                if isinstance(node.op, ast.Sub):
                    out = left - right
                elif isinstance(node.op, ast.Mult):
                    out = left * right
                elif isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)):
                    if right == 0:
                        raise ConditionError("条件表达式中出现除以零")
                    if isinstance(node.op, ast.Div):
                        out = left / right
                    elif isinstance(node.op, ast.FloorDiv):
                        out = left // right
                    else:
                        out = left % right
                else:
                    raise ConditionError(f"不支持的运算符: {type(node.op).__name__}")
            if isinstance(out, float) and not math.isfinite(out):
                raise ConditionError("条件表达式数值运算溢出或产生非法浮点数")
            return out

        if isinstance(node, ast.Compare):
            left = eval_node(node.left)
            for op, comp in zip(node.ops, node.comparators, strict=True):
                right = eval_node(comp)
                if isinstance(op, ast.Eq):
                    ok = left == right
                elif isinstance(op, ast.NotEq):
                    ok = left != right
                elif isinstance(op, ast.Is):
                    ok = left is right
                elif isinstance(op, ast.IsNot):
                    ok = left is not right
                elif isinstance(op, (ast.In, ast.NotIn)):
                    if isinstance(right, str):
                        if not isinstance(left, str):
                            raise ConditionError(
                                f"成员判断 'in str' 左侧必须为 str，实际得到 {type(left).__name__}"
                            )
                        contains = left in right
                    elif isinstance(right, (tuple, list, set)):
                        contains = left in right
                    else:
                        raise ConditionError(
                            f"成员判断右侧仅支持 str/tuple/list/set，实际得到 {type(right).__name__}"
                        )
                    ok = contains if isinstance(op, ast.In) else not contains
                else:
                    if type(left) is bool or type(right) is bool:
                        raise ConditionError("条件表达式禁止对 bool 执行大小比较")
                    try:
                        if isinstance(op, ast.Lt):
                            ok = left < right
                        elif isinstance(op, ast.LtE):
                            ok = left <= right
                        elif isinstance(op, ast.Gt):
                            ok = left > right
                        elif isinstance(op, ast.GtE):
                            ok = left >= right
                        else:
                            raise ConditionError(f"不支持的比较运算符: {type(op).__name__}")
                    except TypeError as exc:
                        raise ConditionError(
                            f"无法比较 {type(left).__name__} 与 {type(right).__name__}"
                        ) from exc
                if not ok:
                    return False
                left = right
            return True

        if isinstance(node, ast.Tuple):
            return tuple(eval_node(elt) for elt in node.elts)
        if isinstance(node, ast.List):
            return [eval_node(elt) for elt in node.elts]
        if isinstance(node, ast.Set):
            items = [eval_node(elt) for elt in node.elts]
            try:
                return set(items)
            except TypeError as exc:
                raise ConditionError("集合字面量包含不可哈希元素") from exc

        raise ConditionError(f"不支持的表达式节点: {type(node).__name__}")

    result = eval_node(tree)
    final_bool = require_bool(result, "条件表达式结果")
    return final_bool, referenced


@dataclass(frozen=True)
class IfDecision:
    node_id: str
    condition: str
    status: Literal["resolved", "error", "pending"]
    result: bool | None
    selected_port: Literal["true", "false"] | None
    unselected_port: Literal["true", "false"] | None
    referenced_variables: tuple[str, ...] = ()
    referenced_values: dict[str, Any] = field(default_factory=dict)
    resolved_source: dict[str, str] | None = None
    error: str | None = None
    cache_state: Literal["fresh", "stale", "uncached"] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "node_id": self.node_id,
            "condition": self.condition,
            "status": self.status,
            "result": self.result,
            "selected_port": self.selected_port,
            "unselected_port": self.unselected_port,
            "referenced_variables": list(self.referenced_variables),
            "referenced_values": copy.deepcopy(self.referenced_values),
            "resolved_source": copy.deepcopy(self.resolved_source),
            "error": self.error,
        }
        if self.cache_state is not None:
            payload["cache_state"] = self.cache_state
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> IfDecision:
        return cls(
            node_id=data["node_id"],
            condition=data.get("condition", ""),
            status=data["status"],
            result=data.get("result"),
            selected_port=data.get("selected_port"),
            unselected_port=data.get("unselected_port"),
            referenced_variables=tuple(data.get("referenced_variables") or ()),
            referenced_values=copy.deepcopy(data.get("referenced_values") or {}),
            resolved_source=copy.deepcopy(data.get("resolved_source")),
            error=data.get("error"),
            cache_state=data.get("cache_state"),
        )


@dataclass
class RoutingPlan:
    decisions: dict[str, IfDecision] = field(default_factory=dict)
    active_nodes: set[str] = field(default_factory=set)
    inactive_nodes: set[str] = field(default_factory=set)
    inactive_edges: set[str] = field(default_factory=set)

    def to_dict(self) -> dict[str, Any]:
        return {
            "decisions": {nid: d.to_dict() for nid, d in sorted(self.decisions.items())},
            "active_nodes": sorted(self.active_nodes),
            "inactive_nodes": sorted(self.inactive_nodes),
            "inactive_edges": sorted(self.inactive_edges),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RoutingPlan:
        return cls(
            decisions={
                nid: IfDecision.from_dict(item)
                for nid, item in (data.get("decisions") or {}).items()
            },
            active_nodes=set(data.get("active_nodes") or ()),
            inactive_nodes=set(data.get("inactive_nodes") or ()),
            inactive_edges=set(data.get("inactive_edges") or ()),
        )


def resolve_graph_variables(
    graph: Any, variable_values: dict[str, Any] | None = None
) -> tuple[dict[str, Any], set[str]]:
    """Resolve effective workflow variable values for conditional evaluation."""
    overrides = graph.variable_values if variable_values is None else variable_values
    overrides = overrides or {}
    resolved: dict[str, Any] = {}
    declared = set((graph.variables or {}).keys())
    for name, decl in (graph.variables or {}).items():
        val = overrides.get(name, decl.default)
        if decl.type == "float" and type(val) in (int, float):
            with suppress(OverflowError):
                val = float(val)
        elif decl.type == "int" and isinstance(val, str):
            with suppress(ValueError):
                val = parse_int64(name, val)
        resolved[name] = copy.deepcopy(val)
    return resolved, declared


def evaluate_if_node(
    node: Any,
    graph: Any,
    resolved_vars: dict[str, Any],
    declared_vars: set[str],
) -> IfDecision:
    """Evaluate a single IF node against ``resolved_vars``."""
    bound_var = (node.param_bindings or {}).get(IF_CONDITION_PARAM)
    extra_vars: list[str] = []
    if bound_var is not None:
        if bound_var not in declared_vars:
            return IfDecision(
                node_id=node.id,
                condition="",
                status="error",
                result=None,
                selected_port=None,
                unselected_port=None,
                referenced_variables=(bound_var,),
                referenced_values={},
                error=f"IF 条件绑定的变量 {bound_var!r} 未声明（可能已删除）",
            )
        decl = graph.variables[bound_var]
        if decl.type not in ("code", "string"):
            return IfDecision(
                node_id=node.id,
                condition="",
                status="error",
                result=None,
                selected_port=None,
                unselected_port=None,
                referenced_variables=(bound_var,),
                referenced_values={bound_var: copy.deepcopy(resolved_vars.get(bound_var))},
                error=f"IF 条件绑定变量 {bound_var!r} 类型不匹配: 声明 {decl.type}, 需要 code 或 string",
            )
        raw_expr = resolved_vars.get(bound_var)
        extra_vars.append(bound_var)
        if not isinstance(raw_expr, str):
            return IfDecision(
                node_id=node.id,
                condition="",
                status="error",
                result=None,
                selected_port=None,
                unselected_port=None,
                referenced_variables=(bound_var,),
                referenced_values={bound_var: copy.deepcopy(raw_expr)},
                error=f"IF 条件绑定变量 {bound_var!r} 未提供字符串值",
            )
        expr = raw_expr
    else:
        raw_expr = (node.params or {}).get(IF_CONDITION_PARAM, "")
        if raw_expr is None:
            raw_expr = ""
        if not isinstance(raw_expr, str):
            return IfDecision(
                node_id=node.id,
                condition="",
                status="error",
                result=None,
                selected_port=None,
                unselected_port=None,
                error=f"IF 条件必须为字符串，实际得到 {type(raw_expr).__name__}",
            )
        expr = raw_expr

    try:
        result, ast_vars = evaluate_condition(expr, resolved_vars, declared_variables=declared_vars)
    except ConditionError as exc:
        ref_vars = sorted(set(extra_vars))
        with suppress(ConditionError):
            ref_vars = sorted(set(extra_vars) | set(extract_condition_variables(expr)))
        return IfDecision(
            node_id=node.id,
            condition=expr,
            status="error",
            result=None,
            selected_port=None,
            unselected_port=None,
            referenced_variables=tuple(ref_vars),
            referenced_values={
                k: copy.deepcopy(resolved_vars[k]) for k in ref_vars if k in resolved_vars
            },
            error=str(exc),
        )

    all_refs = tuple(sorted(set(extra_vars) | set(ast_vars)))
    selected: Literal["true", "false"] = IF_TRUE_PORT if result else IF_FALSE_PORT
    unselected: Literal["true", "false"] = IF_FALSE_PORT if result else IF_TRUE_PORT
    return IfDecision(
        node_id=node.id,
        condition=expr,
        status="resolved",
        result=result,
        selected_port=selected,
        unselected_port=unselected,
        referenced_variables=all_refs,
        referenced_values={
            k: copy.deepcopy(resolved_vars[k]) for k in all_refs if k in resolved_vars
        },
        error=None,
    )


def resolve_effective_source(
    graph: Any,
    routing: RoutingPlan,
    source_node_id: str,
    source_port: str,
) -> tuple[str, str] | None:
    """Follow a wire backwards through any chain of portals and resolved IF nodes."""
    from hololab.constants import is_portal_in, is_portal_out
    from hololab.gateway.portals import PORTAL_IN_PORT, PORTAL_OUT_PORT, portal_source_id

    nodes = {n.id: n for n in graph.nodes}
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
        if not is_conditional(node):
            return cur_node_id, cur_port
        if cur_port != IF_OUT_PORT:
            return None
        if cur_node_id in visited:
            return None
        visited.add(cur_node_id)
        decision = routing.decisions.get(cur_node_id)
        if decision is None or decision.status != "resolved" or decision.selected_port is None:
            return None
        matching = [
            e
            for e in graph.edges
            if e.target == cur_node_id and e.targetHandle == decision.selected_port
        ]
        if len(matching) != 1:
            return None
        cur_node_id = matching[0].source
        cur_port = matching[0].sourceHandle


def resolve_graph_routing(
    graph: Any,
    *,
    variable_values: dict[str, Any] | None = None,
    use_frozen: bool = False,
    cached_selections: dict[str, dict[str, Any]] | None = None,
    evaluate_on_miss: bool = True,
) -> RoutingPlan:
    """Compute active/inactive nodes and edges for ``graph`` under the active variables.

    Backward reachability from all terminal executable sinks follows ONLY the
    selected branch of each reached IF node. Any node reachable exclusively via
    unselected IF input(s) is marked inactive and skipped; shared dependencies
    that also feed another active consumer remain active.

    When ``cached_selections`` is supplied, IF nodes whose persisted
    ``input_signature`` still matches the current effective condition and
    referenced variable values reuse the cached decision without re-evaluating
    the AST. When ``evaluate_on_miss`` is False, uncached or stale IF nodes emit
    a ``pending`` decision rather than evaluating eagerly in background display
    analysis.
    """
    if use_frozen and variable_values is None:
        frozen = (getattr(graph, "execution", None) or {}).get("conditional_routing")
        if isinstance(frozen, dict) and "active_nodes" in frozen:
            return RoutingPlan.from_dict(frozen)

    cosmetic = {"view", "comment"}
    exec_nodes = {n.id: n for n in graph.nodes if n.kind not in cosmetic}
    if not any(is_conditional(n) for n in exec_nodes.values()):
        return RoutingPlan(
            decisions={},
            active_nodes=set(exec_nodes),
            inactive_nodes=set(),
            inactive_edges=set(),
        )

    from hololab.gateway.portals import portal_virtual_links

    incoming: dict[str, list[Any]] = defaultdict(list)
    outgoing: dict[str, list[Any]] = defaultdict(list)
    portal_in_for_out: dict[str, str] = {}
    for edge in graph.edges:
        if edge.source in exec_nodes and edge.target in exec_nodes:
            incoming[edge.target].append(edge)
            outgoing[edge.source].append(edge)
    for src_id, dst_id in portal_virtual_links(graph, node_by_id=exec_nodes):
        if src_id in exec_nodes and dst_id in exec_nodes:
            portal_in_for_out[dst_id] = src_id
            outgoing[src_id].append((src_id, dst_id))

    resolved_vars, declared_vars = resolve_graph_variables(graph, variable_values)
    match_cached = None
    resolve_cond_text = None
    if cached_selections is not None or not evaluate_on_miss:
        from hololab.gateway.if_selection_cache import (
            match_cached_if_decision,
            resolve_if_condition_text,
        )

        match_cached = match_cached_if_decision
        resolve_cond_text = resolve_if_condition_text

    sinks = [nid for nid in exec_nodes if not outgoing[nid]]
    active_nodes: set[str] = set()
    decisions: dict[str, IfDecision] = {}
    inactive_edges: set[str] = set()

    queue: deque[str] = deque(sinks)
    while queue:
        nid = queue.popleft()
        if nid in active_nodes:
            continue
        active_nodes.add(nid)
        node = exec_nodes[nid]
        if is_conditional(node):
            raw_entry = cached_selections.get(nid) if cached_selections is not None else None
            cached = (
                match_cached(raw_entry, node, graph, resolved_vars)
                if (raw_entry is not None and match_cached is not None)
                else None
            )
            if cached is not None:
                decision = IfDecision(
                    node_id=cached.node_id,
                    condition=cached.condition,
                    status=cached.status,
                    result=cached.result,
                    selected_port=cached.selected_port,
                    unselected_port=cached.unselected_port,
                    referenced_variables=cached.referenced_variables,
                    referenced_values=cached.referenced_values,
                    resolved_source=None,
                    error=cached.error,
                    cache_state="fresh",
                )
            elif evaluate_on_miss:
                decision = evaluate_if_node(node, graph, resolved_vars, declared_vars)
            else:
                cond_text = (
                    resolve_cond_text(node, graph, resolved_vars)[0]
                    if resolve_cond_text is not None
                    else None
                )
                decision = IfDecision(
                    node_id=nid,
                    condition=cond_text or "",
                    status="pending",
                    result=None,
                    selected_port=None,
                    unselected_port=None,
                    referenced_variables=(),
                    referenced_values={},
                    resolved_source=None,
                    error=None,
                    cache_state="stale" if raw_entry is not None else "uncached",
                )
            decisions[nid] = decision
            if decision.status == "resolved":
                for edge in incoming[nid]:
                    if edge.targetHandle == decision.selected_port:
                        if edge.source not in active_nodes:
                            queue.append(edge.source)
                    else:
                        inactive_edges.add(edge.id)
            elif decision.status == "pending":
                for edge in incoming[nid]:
                    if edge.source not in active_nodes:
                        queue.append(edge.source)
            else:
                for edge in incoming[nid]:
                    inactive_edges.add(edge.id)
        else:
            src_portal_id = portal_in_for_out.get(nid)
            if src_portal_id is not None and src_portal_id not in active_nodes:
                queue.append(src_portal_id)
            for edge in incoming[nid]:
                if edge.source not in active_nodes:
                    queue.append(edge.source)

    inactive_nodes = set(exec_nodes) - active_nodes
    for edge in graph.edges:
        if edge.target in inactive_nodes:
            inactive_edges.add(edge.id)

    plan = RoutingPlan(
        decisions=decisions,
        active_nodes=active_nodes,
        inactive_nodes=inactive_nodes,
        inactive_edges=inactive_edges,
    )

    # Populate resolved_source on each resolved IF decision for snapshot traceability.
    enriched_decisions: dict[str, IfDecision] = {}
    for nid, decision in decisions.items():
        if decision.status == "resolved":
            src = resolve_effective_source(graph, plan, nid, IF_OUT_PORT)
            enriched_decisions[nid] = IfDecision(
                node_id=decision.node_id,
                condition=decision.condition,
                status=decision.status,
                result=decision.result,
                selected_port=decision.selected_port,
                unselected_port=decision.unselected_port,
                referenced_variables=decision.referenced_variables,
                referenced_values=decision.referenced_values,
                resolved_source={"node_id": src[0], "port": src[1]} if src else None,
                error=decision.error,
                cache_state=decision.cache_state,
            )
        else:
            enriched_decisions[nid] = decision
    plan.decisions = enriched_decisions
    return plan


def active_task_node_ids(graph: Any, routing: RoutingPlan | None = None) -> set[str]:
    """Return IDs of task nodes active under ``routing``."""
    from hololab.gateway.workflows import is_task_node

    plan = routing if routing is not None else resolve_graph_routing(graph, use_frozen=True)
    return {n.id for n in graph.nodes if is_task_node(n) and n.id in plan.active_nodes}


def is_unselected_if_input_edge(
    graph: Any,
    routing: RoutingPlan,
    edge: Any,
    *,
    node_by_id: dict[str, Any] | None = None,
) -> bool:
    """Return True iff ``edge`` feeds an unselected (or errored) input port of an IF node.

    Unlike ``edge.id in routing.inactive_edges``, this returns False for normal
    internal edges inside an inactive branch (e.g. ``prep_rig -> rig_node``),
    so manual single-node execution and branch-internal dependency checks still
    honor those real dependencies without ever crossing into active downstream.
    """
    nodes = node_by_id if node_by_id is not None else {n.id: n for n in graph.nodes}
    target = nodes.get(edge.target)
    if target is None or not is_conditional(target):
        return False
    decision = routing.decisions.get(edge.target)
    if decision is not None:
        if decision.status == "resolved":
            return edge.targetHandle != decision.selected_port
        return decision.status != "pending"
    return edge.id in routing.inactive_edges


def resolve_target_routing(
    graph: Any,
    target_id: str,
    *,
    base_routing: RoutingPlan | None = None,
    variable_values: dict[str, Any] | None = None,
) -> RoutingPlan:
    """Return a RoutingPlan whose ``decisions`` also cover any IF nodes feeding ``target_id``.

    Preserves ``active_nodes``, ``inactive_nodes``, and ``inactive_edges`` of
    ``base_routing`` so manually running an inactive branch node never flips
    outer IF choices or changes whole-graph active/inactive membership.
    """
    plan = (
        base_routing
        if base_routing is not None
        else resolve_graph_routing(
            graph, variable_values=variable_values, use_frozen=variable_values is None
        )
    )
    node_by_id = {n.id: n for n in graph.nodes}
    if target_id not in node_by_id:
        return plan

    from hololab.constants import is_portal_out
    from hololab.gateway.portals import portal_source_id

    incoming: dict[str, list[Any]] = defaultdict(list)
    for edge in graph.edges:
        incoming[edge.target].append(edge)

    decisions = dict(plan.decisions)
    resolved_vars = None
    declared_vars = None
    visited: set[str] = set()
    stack: list[str] = [target_id]
    changed = False

    while stack:
        nid = stack.pop()
        if nid in visited:
            continue
        visited.add(nid)
        node = node_by_id.get(nid)
        if node is None:
            continue
        if is_portal_out(node):
            src_portal_id = portal_source_id(node)
            if src_portal_id and src_portal_id in node_by_id and src_portal_id not in visited:
                stack.append(src_portal_id)
            continue
        if is_conditional(node):
            decision = decisions.get(nid)
            if decision is None or decision.status == "pending":
                if resolved_vars is None:
                    resolved_vars, declared_vars = resolve_graph_variables(graph, variable_values)
                decision = evaluate_if_node(node, graph, resolved_vars, declared_vars)
                decisions[nid] = decision
                changed = True
            if decision.status == "resolved":
                for edge in incoming.get(nid, ()):
                    if edge.targetHandle == decision.selected_port and edge.source not in visited:
                        stack.append(edge.source)
        else:
            for edge in incoming.get(nid, ()):
                if edge.source not in visited:
                    stack.append(edge.source)

    if not changed:
        return plan

    updated = RoutingPlan(
        decisions=decisions,
        active_nodes=set(plan.active_nodes),
        inactive_nodes=set(plan.inactive_nodes),
        inactive_edges=set(plan.inactive_edges),
    )
    enriched: dict[str, IfDecision] = {}
    for nid, decision in decisions.items():
        if decision.status == "resolved":
            src = resolve_effective_source(graph, updated, nid, IF_OUT_PORT)
            enriched[nid] = IfDecision(
                node_id=decision.node_id,
                condition=decision.condition,
                status=decision.status,
                result=decision.result,
                selected_port=decision.selected_port,
                unselected_port=decision.unselected_port,
                referenced_variables=decision.referenced_variables,
                referenced_values=decision.referenced_values,
                resolved_source={"node_id": src[0], "port": src[1]} if src else None,
                error=decision.error,
                cache_state=decision.cache_state,
            )
        else:
            enriched[nid] = decision
    updated.decisions = enriched
    return updated


def with_all_if_decisions(
    graph: Any,
    base_routing: RoutingPlan,
    *,
    variable_values: dict[str, Any] | None = None,
) -> RoutingPlan:
    """Return a copy of ``base_routing`` whose ``decisions`` also include inactive nested IFs.

    Preserves ``active_nodes``, ``inactive_nodes``, and ``inactive_edges`` verbatim.
    Used when comparing two graph states for reuse/invalidation so a nested IF
    whose condition and selected upstream never changed is not spuriously treated
    as changed merely because an outer IF flipped to activate its branch.
    """
    missing = [n for n in graph.nodes if is_conditional(n) and n.id not in base_routing.decisions]
    if not missing:
        return base_routing
    resolved_vars, declared_vars = resolve_graph_variables(graph, variable_values)
    decisions = dict(base_routing.decisions)
    for node in missing:
        decisions[node.id] = evaluate_if_node(node, graph, resolved_vars, declared_vars)
    updated = RoutingPlan(
        decisions=decisions,
        active_nodes=set(base_routing.active_nodes),
        inactive_nodes=set(base_routing.inactive_nodes),
        inactive_edges=set(base_routing.inactive_edges),
    )
    enriched: dict[str, IfDecision] = {}
    for nid, decision in decisions.items():
        if decision.status == "resolved":
            src = resolve_effective_source(graph, updated, nid, IF_OUT_PORT)
            enriched[nid] = IfDecision(
                node_id=decision.node_id,
                condition=decision.condition,
                status=decision.status,
                result=decision.result,
                selected_port=decision.selected_port,
                unselected_port=decision.unselected_port,
                referenced_variables=decision.referenced_variables,
                referenced_values=decision.referenced_values,
                resolved_source={"node_id": src[0], "port": src[1]} if src else None,
                error=decision.error,
                cache_state=decision.cache_state,
            )
        else:
            enriched[nid] = decision
    updated.decisions = enriched
    return updated


def downstream_closures_within_branches(
    graph: Any,
    start_ids: set[str],
    routing: RoutingPlan | None = None,
) -> set[str]:
    """Downstream closure following all edges except unselected IF input edges.

    Propagates invalidation inside an inactive branch (e.g. ``prep_rig -> rig``)
    and from shared upstreams into both branches, while NEVER crossing an
    unselected IF input edge into active downstream nodes.
    """
    from hololab.gateway.portals import portal_virtual_links
    from hololab.gateway.workflows import is_algorithm_node

    if not start_ids:
        return set()
    plan = routing if routing is not None else resolve_graph_routing(graph, use_frozen=True)
    node_by_id = {n.id: n for n in graph.nodes}
    node_ids = {n.id for n in graph.nodes if is_algorithm_node(n)}
    roots = start_ids & node_ids
    if not roots:
        return set()
    outgoing: dict[str, list[str]] = defaultdict(list)
    for e in graph.edges:
        if is_unselected_if_input_edge(graph, plan, e, node_by_id=node_by_id):
            continue
        if e.source in node_ids and e.target in node_ids:
            outgoing[e.source].append(e.target)
    for src_id, dst_id in portal_virtual_links(graph, node_by_id=node_by_id):
        if src_id in node_ids and dst_id in node_ids:
            outgoing[src_id].append(dst_id)
    seen: set[str] = set()
    stack = list(roots)
    while stack:
        curr = stack.pop()
        if curr in seen:
            continue
        seen.add(curr)
        for nxt in outgoing.get(curr, ()):
            if nxt not in seen:
                stack.append(nxt)
    return seen


def active_downstream_closures(
    graph: Any,
    start_ids: set[str],
    routing: RoutingPlan | None = None,
) -> set[str]:
    """Downstream closure following only active edges (never across unselected IF inputs)."""
    from hololab.gateway.portals import portal_virtual_links
    from hololab.gateway.workflows import is_algorithm_node

    if not start_ids:
        return set()
    plan = routing if routing is not None else resolve_graph_routing(graph, use_frozen=True)
    node_ids = {n.id for n in graph.nodes if is_algorithm_node(n)}
    roots = start_ids & node_ids
    if not roots:
        return set()
    outgoing: dict[str, list[str]] = defaultdict(list)
    for e in graph.edges:
        if e.id in plan.inactive_edges:
            continue
        if e.source in node_ids and e.target in node_ids:
            outgoing[e.source].append(e.target)
    for src_id, dst_id in portal_virtual_links(graph):
        if (
            src_id in node_ids
            and dst_id in node_ids
            and src_id not in plan.inactive_nodes
            and dst_id not in plan.inactive_nodes
        ):
            outgoing[src_id].append(dst_id)
    seen: set[str] = set()
    stack = list(roots)
    while stack:
        curr = stack.pop()
        if curr in seen:
            continue
        seen.add(curr)
        for nxt in outgoing.get(curr, ()):
            if nxt not in seen:
                stack.append(nxt)
    return seen


def resolve_if_port_types(
    node: Any, graph: Any, node_by_id: dict[str, Any], packs_by_key: dict[Any, Any]
):
    """Resolve IF output PortTypeIR from the active branch's upstream producer."""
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

    routing = resolve_graph_routing(graph, use_frozen=True)
    decision = routing.decisions.get(node.id)
    if decision is None:
        resolved_vars, declared_vars = resolve_graph_variables(graph)
        decision = evaluate_if_node(node, graph, resolved_vars, declared_vars)

    def _port_ir(val, *, decl_tags=None, decl_arrayed=False, decl_dims=None):
        f = legacy(val)
        return PortTypeIR(
            declaration=Declaration(
                tags=decl_tags if decl_tags is not None else (f["tags"] or ["any"]),
                arrayed=decl_arrayed if decl_tags is not None else f["arrayed"],
                dim_labels=decl_dims if decl_dims is not None else f["dim_labels"],
            ),
            views=views_from_aggregate(val, "none"),
            runtime=unknown_runtime(),
        )

    any_type = ObjectType(tags=["any"])
    branch_types: dict[str, Any] = {}
    for port in (IF_TRUE_PORT, IF_FALSE_PORT):
        matching = [e for e in graph.edges if e.target == node.id and e.targetHandle == port]
        if len(matching) == 1:
            src = node_by_id.get(matching[0].source)
            src_pack = port_view(src, packs_by_key) if src else None
            if (
                src is not None
                and src_pack is not None
                and matching[0].sourceHandle in src_pack.outputs
            ):
                # Guard cycles by stripping edges targeting this IF node in the sub-walk.
                sub_graph = graph.model_copy(
                    update={"edges": [e for e in graph.edges if e.target != node.id]}
                )
                src_types, _ = resolved_port_types(
                    src, src_pack, sub_graph, node_by_id, packs_by_key
                )
                branch_types[port] = src_types.outputs[matching[0].sourceHandle].views.aggregate

    if decision.status == "resolved" and decision.selected_port in branch_types:
        out_type = branch_types[decision.selected_port]
    elif decision.status != "resolved":
        out_type = UnknownType(reason="invalid-if-condition")
    else:
        out_type = UnknownType(reason="unconnected-if-branch")

    out_legacy = legacy(out_type)
    inputs_ir = {
        IF_TRUE_PORT: _port_ir(any_type, decl_tags=["any"], decl_arrayed=False, decl_dims=[]),
        IF_FALSE_PORT: _port_ir(any_type, decl_tags=["any"], decl_arrayed=False, decl_dims=[]),
    }
    outputs_ir = {IF_OUT_PORT: _port_ir(out_type)}
    return PortTypes(inputs=inputs_ir, outputs=outputs_ir), {IF_OUT_PORT: out_legacy}
