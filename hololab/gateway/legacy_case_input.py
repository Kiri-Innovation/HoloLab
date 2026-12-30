"""Legacy graph-value API adapter. Case execution always addresses a Case ID."""

import json

from fastapi import HTTPException


def case_variable_key(name, declaration):
    alias = (declaration.model_extra or {}).get("case_value_key") if declaration else None
    return alias if isinstance(alias, str) and alias else name


def values_by_key(graph):
    values = {}
    for name, value in graph.variable_values.items():
        declaration = graph.variables.get(name)
        key = case_variable_key(name, declaration)
        if key in values:
            raise ValueError("Legacy workflow variable keys are ambiguous")
        values[key] = value
    return values


async def project_graph(store, row):
    """Project old graph fields for callers of the unscoped workflow API."""
    async with store._db.read() as conn:
        links = await conn.execute_fetchall(
            """SELECT c.values_json
               FROM workflow_graph_case_compat l JOIN workflow_cases c USING (workflow_id, case_id)
               WHERE l.workflow_id=?""",
            (row.workflow_id,),
        )
    if not links:
        return row.graph
    saved = json.loads(links[0][0])
    graph = row.graph.model_copy(deep=True)
    keys = {
        name: case_variable_key(name, declaration) for name, declaration in graph.variables.items()
    }
    graph.variable_values = {key: value for key, value in saved.items() if key not in keys.values()}
    graph.variable_values.update({name: saved[key] for name, key in keys.items() if key in saved})
    return graph


async def plan_graph_values(conn, workflow_id, authored):
    """Resolve an explicit legacy write and reject competing Case edits."""
    values = values_by_key(authored)
    links = await conn.execute_fetchall(
        """SELECT c.case_id, c.values_json, c.revision, l.last_values_json, l.last_revision
           FROM workflow_graph_case_compat l JOIN workflow_cases c USING (workflow_id, case_id)
           WHERE l.workflow_id=?""",
        (workflow_id,),
    )
    if not links:
        if not values:
            return
        rows = await conn.execute_fetchall(
            """SELECT case_id, values_json, revision FROM workflow_cases
               WHERE workflow_id=? AND archived_ts IS NULL LIMIT 2""",
            (workflow_id,),
        )
        if len(rows) != 1:
            raise HTTPException(409, "Specify a Case ID to edit workflow values.")
        case_id, current_raw, revision = rows[0]
        last_raw, last_revision = current_raw, 0
    else:
        case_id, current_raw, revision, last_raw, last_revision = links[0]
    current = json.loads(current_raw)
    last = json.loads(last_raw)
    # A legacy graph edit may resend values unchanged while a Case client
    # edits concurrently. Preserve the Case client's changes in that case.
    live_keys = {
        case_variable_key(name, declaration) for name, declaration in authored.variables.items()
    } | values.keys()
    if links and values == {key: value for key, value in last.items() if key in live_keys}:
        return
    if revision != last_revision and values != {
        key: value for key, value in current.items() if key in live_keys
    }:
        raise HTTPException(409, "Case values changed. Edit values through the Cases API.")
    merged = {key: value for key, value in current.items() if key not in live_keys}
    merged.update(values)
    packed = json.dumps(merged, allow_nan=False)
    return case_id, revision, packed, merged != current


async def write_graph_values(conn, workflow_id, authored):
    change = await plan_graph_values(conn, workflow_id, authored)
    if change is None:
        return
    case_id, revision, packed, changed = change
    if changed:
        revision += 1
        await conn.execute(
            "UPDATE workflow_cases SET values_json=?,revision=? WHERE workflow_id=? AND case_id=?",
            (packed, revision, workflow_id, case_id),
        )
    await conn.execute(
        """INSERT INTO workflow_graph_case_compat VALUES (?, ?, ?, ?)
           ON CONFLICT(workflow_id) DO UPDATE
           SET last_values_json=excluded.last_values_json,last_revision=excluded.last_revision""",
        (workflow_id, case_id, packed, revision),
    )
