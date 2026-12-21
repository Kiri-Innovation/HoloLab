"""Lightweight per-Case IF selection cache.

Stores evaluated IF branch decisions keyed by ``(workflow_id, case_id, node_id)``
without creating Jobs, Runs, or Snapshots. Every cached entry records a canonical
``input_signature`` over the effective condition expression and the exact typed
values of its referenced variables so:

- Opening a canvas or switching Cases immediately restores matching cached
  selections without waiting for ``/analyze`` or re-evaluating the AST.
- Editing the condition or any referenced variable's effective value immediately
  invalidates the cache entry (marked stale / 待刷新); unrelated edits do not.
- Rewiring edges never reuses a stale ``resolved_source``: callers always compute
  the concrete upstream producer from live graph edges + ``selected_port``.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from hololab.constants import is_conditional
from hololab.gateway.conditional import (
    IF_CONDITION_PARAM,
    IfDecision,
    RoutingPlan,
    resolve_graph_variables,
)

_DDL = """
CREATE TABLE IF NOT EXISTS case_if_selections (
    workflow_id TEXT NOT NULL REFERENCES workflows(workflow_id) ON DELETE CASCADE,
    case_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    condition_expr TEXT NOT NULL,
    input_signature TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT NOT NULL,
    updated_ts REAL NOT NULL,
    PRIMARY KEY (workflow_id, case_id, node_id)
);
"""


def _typed_value_token(value: Any) -> list[Any]:
    """Encode a JSON scalar/value with its Python type so True != 1 and False != 0."""
    if value is None:
        return ["null", None]
    if isinstance(value, bool):
        return ["bool", value]
    if isinstance(value, int):
        return ["int", value]
    if isinstance(value, float):
        return ["float", value]
    if isinstance(value, str):
        return ["str", value]
    return [type(value).__name__, value]


def resolve_if_condition_text(
    node: Any,
    graph: Any,
    resolved_vars: dict[str, Any],
) -> tuple[str | None, str | None]:
    """Return ``(effective_condition_str, bound_var_name)`` without evaluating AST."""
    bound_var = (node.param_bindings or {}).get(IF_CONDITION_PARAM)
    if bound_var:
        if bound_var not in (getattr(graph, "variables", None) or {}):
            return None, bound_var
        decl = graph.variables[bound_var]
        if decl.type not in ("code", "string"):
            return None, bound_var
        raw_expr = resolved_vars.get(bound_var)
        if not isinstance(raw_expr, str):
            return None, bound_var
        return raw_expr, bound_var
    raw_expr = (node.params or {}).get(IF_CONDITION_PARAM, "")
    if raw_expr is None:
        raw_expr = ""
    if not isinstance(raw_expr, str):
        return None, None
    return raw_expr, None


def compute_if_input_signature(
    condition_expr: str,
    referenced_variables: list[str] | tuple[str, ...],
    resolved_vars: dict[str, Any],
    *,
    bound_var: str | None = None,
) -> str:
    """Canonical SHA-256 digest of effective condition + referenced variable values."""
    names = sorted(set(referenced_variables) | ({bound_var} if bound_var else set()))
    payload = {
        "v": 1,
        "condition": condition_expr,
        "bound_var": bound_var,
        "vars": [
            [name, True, _typed_value_token(resolved_vars[name])]
            if name in resolved_vars
            else [name, False, None]
            for name in names
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def match_cached_if_decision(
    cached_entry: dict[str, Any] | None,
    node: Any,
    graph: Any,
    resolved_vars: dict[str, Any],
) -> IfDecision | None:
    """Return the cached ``IfDecision`` iff its ``input_signature`` still matches."""
    if not cached_entry:
        return None
    raw_decision = cached_entry.get("decision")
    stored_sig = cached_entry.get("input_signature")
    if not isinstance(raw_decision, dict) or not isinstance(stored_sig, str):
        return None
    condition_expr, bound_var = resolve_if_condition_text(node, graph, resolved_vars)
    if condition_expr is None:
        return None
    ref_vars = raw_decision.get("referenced_variables") or []
    current_sig = compute_if_input_signature(
        condition_expr,
        ref_vars,
        resolved_vars,
        bound_var=bound_var,
    )
    if current_sig != stored_sig:
        return None
    # Never trust a cached resolved_source across edge edits; caller recomputes from live edges.
    sanitized = dict(raw_decision)
    sanitized["resolved_source"] = None
    return IfDecision.from_dict(sanitized)


async def ensure_if_selection_table(conn) -> None:
    await conn.executescript(_DDL)


async def load_workflow_if_selections(
    conn,
    workflow_id: str,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Load all cached IF selections for a workflow, grouped by ``case_id -> node_id``."""
    try:
        async with conn.execute(
            """
            SELECT case_id, node_id, condition_expr, input_signature, status, result_json, updated_ts
            FROM case_if_selections
            WHERE workflow_id = ?
            """,
            (workflow_id,),
        ) as cur:
            rows = await cur.fetchall()
    except Exception:
        return {}
    by_case: dict[str, dict[str, dict[str, Any]]] = {}
    for case_id, node_id, condition_expr, input_signature, status, result_json, updated_ts in rows:
        try:
            decision = json.loads(result_json)
        except Exception:
            continue
        by_case.setdefault(case_id, {})[node_id] = {
            "node_id": node_id,
            "case_id": case_id,
            "condition_expr": condition_expr,
            "input_signature": input_signature,
            "status": status,
            "decision": decision,
            "updated_ts": updated_ts,
        }
    return by_case


async def load_case_if_selections(
    conn,
    workflow_id: str,
    case_id: str,
) -> dict[str, dict[str, Any]]:
    """Load cached IF selections for one Case, keyed by ``node_id``."""
    try:
        async with conn.execute(
            """
            SELECT node_id, condition_expr, input_signature, status, result_json, updated_ts
            FROM case_if_selections
            WHERE workflow_id = ? AND case_id = ?
            """,
            (workflow_id, case_id),
        ) as cur:
            rows = await cur.fetchall()
    except Exception:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for node_id, condition_expr, input_signature, status, result_json, updated_ts in rows:
        try:
            decision = json.loads(result_json)
        except Exception:
            continue
        out[node_id] = {
            "node_id": node_id,
            "case_id": case_id,
            "condition_expr": condition_expr,
            "input_signature": input_signature,
            "status": status,
            "decision": decision,
            "updated_ts": updated_ts,
        }
    return out


async def upsert_if_selection(
    conn,
    workflow_id: str,
    case_id: str,
    node_id: str,
    *,
    decision: IfDecision,
    input_signature: str,
    updated_ts: float | None = None,
) -> float:
    ts = time.time() if updated_ts is None else float(updated_ts)
    # Persist decision without resolved_source so rewiring edges never cites an old source.
    payload = decision.to_dict()
    payload["resolved_source"] = None
    await conn.execute(
        """
        INSERT INTO case_if_selections (
            workflow_id, case_id, node_id, condition_expr, input_signature, status, result_json, updated_ts
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(workflow_id, case_id, node_id) DO UPDATE SET
            condition_expr = excluded.condition_expr,
            input_signature = excluded.input_signature,
            status = excluded.status,
            result_json = excluded.result_json,
            updated_ts = excluded.updated_ts
        """,
        (
            workflow_id,
            case_id,
            node_id,
            decision.condition,
            input_signature,
            decision.status,
            json.dumps(payload, ensure_ascii=False),
            ts,
        ),
    )
    return ts


async def upsert_routing_if_selections(
    conn,
    workflow_id: str,
    case_id: str,
    graph: Any,
    routing: RoutingPlan,
    *,
    variable_values: dict[str, Any] | None = None,
) -> None:
    """Opportunistically cache freshly evaluated IF decisions after on-demand execution."""
    if not routing.decisions:
        return
    node_by_id = {n.id: n for n in graph.nodes if is_conditional(n)}
    if not node_by_id:
        return
    resolved_vars, _ = resolve_graph_variables(graph, variable_values)
    now = time.time()
    for nid, decision in routing.decisions.items():
        node = node_by_id.get(nid)
        if node is None or decision.status == "pending":
            continue
        cond_text, bound_var = resolve_if_condition_text(node, graph, resolved_vars)
        sig = compute_if_input_signature(
            cond_text if cond_text is not None else decision.condition,
            decision.referenced_variables,
            resolved_vars,
            bound_var=bound_var,
        )
        await upsert_if_selection(
            conn,
            workflow_id,
            case_id,
            nid,
            decision=decision,
            input_signature=sig,
            updated_ts=now,
        )


async def delete_case_if_selections(conn, workflow_id: str, case_id: str) -> None:
    await conn.execute(
        "DELETE FROM case_if_selections WHERE workflow_id = ? AND case_id = ?",
        (workflow_id, case_id),
    )
