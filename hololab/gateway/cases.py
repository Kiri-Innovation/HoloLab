"""Case revisions and execution attempts over immutable workflow definitions."""

from __future__ import annotations

import asyncio
import copy
import json
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Literal

from anyio import to_thread
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr

from hololab.constants import is_constant, is_portal
from hololab.gateway.case_reanchor import (
    CaseVersionReanchorRequest,
    CaseVersionRollbackReanchorRequest,
    reanchor_case_version,
    rollback_reanchored_version,
)
from hololab.gateway.conditional import (
    active_task_node_ids,
    is_conditional,
    resolve_effective_source,
    resolve_graph_routing,
    with_all_if_decisions,
)
from hololab.gateway.legacy_case_input import case_variable_key
from hololab.gateway.preparation import (
    async_catalog_for_graph,
    capture_code_identities,
    digest,
    prepare_execution,
)
from hololab.gateway.workflows import WorkflowGraph, draft_graph, is_task_node
from hololab.logging import get_logger

router = APIRouter(prefix="/api/workflows/{workflow_id}/cases", tags=["cases"])
log = get_logger("gateway.cases")
MAX_CONCURRENT_ATTEMPTS = 2
OPTIONAL_IDENTITY_CONCURRENCY = 8
OPTIONAL_IDENTITY_TIMEOUT_S = 30.0


class CaseName(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class NewCase(CaseName):
    copy_from: str | None = None


class CaseValues(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    revision: int = Field(ge=0)
    values: dict[str, StrictBool | StrictStr | StrictInt | StrictFloat | None]


class CaseOrderRequest(BaseModel):
    case_ids: list[str] = Field(min_length=1)
    expected_order: list[str] | None = None


class BatchRequest(BaseModel):
    mode: Literal["full", "incremental"] = "full"
    batch_id: uuid.UUID
    version_id: str | None = None
    case_ids: list[str] = Field(min_length=1, max_length=50)
    allow_drop_pinned_identities: StrictBool = False


class NodeRequest(BaseModel):
    batch_id: uuid.UUID
    version_id: str | None = None
    case_revision: StrictInt | StrictStr
    expected_draft_updated_ts: float | None = None
    inherit_unrun_identities_from_version_id: str | None = None
    inherit_from_snapshot_id: str | None = None
    preserve_unrun_sibling_identities: StrictBool = False
    allow_drop_pinned_identities: StrictBool = False
    reuse_pinned_head_if_unchanged: StrictBool = False


async def fetch(conn, sql, args=()):
    async with conn.execute(sql, args) as cur:
        return await cur.fetchall()


async def draft_for(app, workflow_id):
    row = await app.state.workflows.get_draft(workflow_id)
    if row is None:
        raise HTTPException(404, "Workflow not found")
    return row


async def case_rows(conn, workflow_id, *, include_archived: bool = False):
    sql = (
        "SELECT case_id,name,values_json,revision,archived_ts FROM workflow_cases "
        "WHERE workflow_id=?"
    )
    if not include_archived:
        sql += " AND archived_ts IS NULL"
    sql += " ORDER BY position"
    rows = await fetch(conn, sql, (workflow_id,))
    if include_archived:
        return [
            {
                "case_id": cid,
                "name": name,
                "values": json.loads(values),
                "revision": rev,
                "archived_ts": archived_ts,
            }
            for cid, name, values, rev, archived_ts in rows
        ]
    return [
        {"case_id": cid, "name": name, "values": json.loads(values), "revision": rev}
        for cid, name, values, rev, _archived_ts in rows
    ]


def checked_case_name(raw):
    name = raw.strip()
    if not name:
        raise HTTPException(422, "Use a non-empty, unique Case name")
    return name


def require_unique_name(rows, name, case_id=None):
    if any(row["case_id"] != case_id and row["name"].casefold() == name.casefold() for row in rows):
        raise HTTPException(409, "Case name already exists")


@router.post("")
async def create_case(workflow_id: str, body: NewCase, request: Request):
    app = request.app
    await draft_for(app, workflow_id)
    name = checked_case_name(body.name)

    async def write(conn):
        all_rows = await case_rows(conn, workflow_id, include_archived=True)
        require_unique_name(all_rows, name)
        source_id = body.copy_from
        if "copy_from" not in body.model_fields_set:
            # The legacy create API omitted this field to clone its graph
            # inputs. New clients choose a source or send explicit null.
            links = await fetch(
                conn,
                "SELECT case_id FROM workflow_graph_case_compat WHERE workflow_id=?",
                (workflow_id,),
            )
            source_id = links[0][0] if links else None
        source = next((row for row in all_rows if row["case_id"] == source_id), None)
        if source_id is not None and source is None:
            raise HTTPException(404, "Source Case not found")
        if source is not None and source.get("archived_ts") is not None:
            raise HTTPException(409, "Cannot copy from an archived Case")
        cid = str(uuid.uuid4())
        values = source["values"] if source else {}
        await conn.execute(
            "INSERT INTO workflow_cases (case_id, workflow_id, name, values_json, revision, position) "
            "SELECT ?, ?, ?, ?, 0, COALESCE(MAX(position) + 1, 0) "
            "FROM workflow_cases WHERE workflow_id=?",
            (cid, workflow_id, name, json.dumps(values), workflow_id),
        )
        return {"case_id": cid, "name": name, "values": values, "revision": 0}

    async with app.state.workflows.case_write_lock:
        return await app.state.db.write(write)


@router.put("/order")
async def reorder_cases(workflow_id: str, body: CaseOrderRequest, request: Request):
    app = request.app
    await draft_for(app, workflow_id)
    requested = [cid.strip() for cid in body.case_ids]
    if any(not cid for cid in requested):
        raise HTTPException(422, "Case IDs must be non-empty strings")
    if len(set(requested)) != len(requested):
        raise HTTPException(422, "Duplicate Case IDs in order")
    if body.expected_order is not None and (
        any(not cid.strip() for cid in body.expected_order)
        or len(set(body.expected_order)) != len(body.expected_order)
    ):
        raise HTTPException(422, "Invalid expected_order")

    async def write(conn):
        all_rows = await case_rows(conn, workflow_id, include_archived=True)
        active_rows = [row for row in all_rows if row["archived_ts"] is None]
        archived_rows = [row for row in all_rows if row["archived_ts"] is not None]
        current_active_ids = [row["case_id"] for row in active_rows]
        if body.expected_order is not None and body.expected_order != current_active_ids:
            raise HTTPException(
                409,
                "Case order changed in another session. Reload the Case list before reordering.",
            )
        active_set = set(current_active_ids)
        archived_set = {row["case_id"] for row in archived_rows}
        requested_set = set(requested)
        archived_hits = [cid for cid in requested if cid in archived_set]
        if archived_hits:
            raise HTTPException(409, "Cannot reorder archived Cases")
        unknown = [cid for cid in requested if cid not in active_set]
        missing = [cid for cid in current_active_ids if cid not in requested_set]
        if unknown or missing:
            parts = []
            if unknown:
                parts.append(f"unknown Case ID(s): {', '.join(unknown)}")
            if missing:
                parts.append(f"missing active Case ID(s): {', '.join(missing)}")
            raise HTTPException(
                422, f"Case order must include every active Case exactly once ({'; '.join(parts)})"
            )

        if requested != current_active_ids:
            final_order = requested + [row["case_id"] for row in archived_rows]
            # Two-phase shift keeps UNIQUE(workflow_id, position) valid during atomic permutation.
            await conn.execute(
                "UPDATE workflow_cases SET position = -rowid WHERE workflow_id=?",
                (workflow_id,),
            )
            await conn.executemany(
                "UPDATE workflow_cases SET position=? WHERE workflow_id=? AND case_id=?",
                [(pos, workflow_id, cid) for pos, cid in enumerate(final_order)],
            )
        return {"cases": await case_rows(conn, workflow_id)}

    async with app.state.workflows.case_write_lock:
        return await app.state.db.write(write)


@router.patch("/{case_id}/name")
async def rename_case(workflow_id: str, case_id: str, body: CaseName, request: Request):
    app = request.app
    await draft_for(app, workflow_id)
    name = checked_case_name(body.name)

    async def write(conn):
        rows = await case_rows(conn, workflow_id, include_archived=True)
        target = next((row for row in rows if row["case_id"] == case_id), None)
        if target is None:
            raise HTTPException(404, "Case not found")
        if target.get("archived_ts") is not None:
            raise HTTPException(409, "Archived Case cannot be renamed; restore it first")
        require_unique_name(rows, name, case_id)
        await conn.execute(
            "UPDATE workflow_cases SET name=? WHERE workflow_id=? AND case_id=? AND archived_ts IS NULL",
            (name, workflow_id, case_id),
        )
        return {"case_id": case_id, "name": name}

    async with app.state.workflows.case_write_lock:
        return await app.state.db.write(write)


@router.put("/{case_id}/values")
async def update_case(workflow_id: str, case_id: str, body: CaseValues, request: Request):
    app = request.app
    draft = await draft_for(app, workflow_id)
    declarations = {
        case_variable_key(name, definition): definition
        for name, definition in draft.graph.variables.items()
    }
    for key, value in body.values.items():
        declaration = declarations.get(key)
        if declaration is None:
            # Preserve overrides for declarations absent from the current
            # draft. An older version may still declare these names.
            continue
        expected = {
            "path": (str,),
            "int": (int,),
            "float": (int, float),
            "bool": (bool,),
            "string": (str,),
            "code": (str,),
        }[declaration.type]
        if value is not None and type(value) not in expected:
            raise HTTPException(422, f"Invalid value type for variable {key!r}")

    async def write(conn):
        if await app.state.workflows._read_updated_ts(conn, workflow_id) != draft.updated_ts:
            raise HTTPException(
                409, "Workflow variables changed. Reload the declarations before editing."
            )
        async with conn.execute(
            "UPDATE workflow_cases SET values_json=?, revision=revision+1 "
            "WHERE workflow_id=? AND case_id=? AND revision=? AND archived_ts IS NULL "
            "RETURNING revision",
            (json.dumps(body.values, allow_nan=False), workflow_id, case_id, body.revision),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            existing = await fetch(
                conn,
                "SELECT archived_ts FROM workflow_cases WHERE workflow_id=? AND case_id=?",
                (workflow_id, case_id),
            )
            if not existing:
                raise HTTPException(404, "Case not found")
            if existing[0][0] is not None:
                raise HTTPException(409, "Archived Case cannot be edited; restore it first")
            raise HTTPException(
                409,
                "Case values changed in another session. Reload the saved values before editing again.",
            )
        return {"case_id": case_id, "values": body.values, "revision": row[0]}

    async with app.state.workflows.case_write_lock:
        return await app.state.db.write(write)


@router.delete("/{case_id}")
async def archive_case(workflow_id: str, case_id: str, request: Request):
    """Recoverable soft-delete: hide a Case from active lists while preserving all history."""
    app = request.app
    await draft_for(app, workflow_id)
    await reconcile(app, workflow_id)

    async def write(conn):
        all_rows = await case_rows(conn, workflow_id, include_archived=True)
        target = next((row for row in all_rows if row["case_id"] == case_id), None)
        if target is None:
            raise HTTPException(404, "Case not found")
        if target["archived_ts"] is not None:
            raise HTTPException(409, "Case is already archived")
        if case_id == "default":
            raise HTTPException(409, "Cannot delete the default Case")
        compat = await fetch(
            conn,
            "SELECT 1 FROM workflow_graph_case_compat WHERE workflow_id=? AND case_id=?",
            (workflow_id, case_id),
        )
        if compat:
            raise HTTPException(409, "Cannot delete the default compatibility Case")
        active_count = sum(1 for row in all_rows if row["archived_ts"] is None)
        if active_count <= 1:
            raise HTTPException(409, "Cannot delete the last remaining Case")
        active_attempt = await fetch(
            conn,
            "SELECT 1 FROM case_attempts WHERE workflow_id=? AND case_id=? "
            "AND state IN ('queued', 'running', 'recovering') LIMIT 1",
            (workflow_id, case_id),
        )
        if active_attempt:
            raise HTTPException(409, "Cannot delete a Case while it has active or queued runs")
        live_job = await fetch(
            conn,
            "SELECT 1 FROM jobs j JOIN snapshots s ON s.snapshot_id=j.snapshot_id "
            "WHERE s.workflow_id=? AND s.case_id=? "
            "AND j.state IN ('pending', 'assigned', 'running', 'orphaned') LIMIT 1",
            (workflow_id, case_id),
        )
        if live_job:
            raise HTTPException(409, "Cannot delete a Case while it has live jobs")
        archived_ts = time.time()
        await conn.execute(
            "UPDATE workflow_cases SET archived_ts=? "
            "WHERE workflow_id=? AND case_id=? AND archived_ts IS NULL",
            (archived_ts, workflow_id, case_id),
        )
        return {
            "case_id": case_id,
            "name": target["name"],
            "archived": True,
            "archived_ts": archived_ts,
            "history_preserved": True,
        }

    async with app.state.workflows.case_write_lock:
        return await app.state.db.write(write)


@router.post("/{case_id}/restore")
async def restore_case(workflow_id: str, case_id: str, request: Request):
    """Restore a previously archived (soft-deleted) Case back into the active list."""
    app = request.app
    await draft_for(app, workflow_id)

    async def write(conn):
        all_rows = await case_rows(conn, workflow_id, include_archived=True)
        target = next((row for row in all_rows if row["case_id"] == case_id), None)
        if target is None:
            raise HTTPException(404, "Case not found")
        if target["archived_ts"] is None:
            raise HTTPException(409, "Case is not archived")
        await conn.execute(
            "UPDATE workflow_cases SET archived_ts=NULL "
            "WHERE workflow_id=? AND case_id=? AND archived_ts IS NOT NULL",
            (workflow_id, case_id),
        )
        return {
            "case_id": case_id,
            "name": target["name"],
            "values": target["values"],
            "revision": target["revision"],
            "archived": False,
            "archived_ts": None,
        }

    async with app.state.workflows.case_write_lock:
        return await app.state.db.write(write)


async def reconcile(app, workflow_id=None):
    """Finish restart recovery only after the actual jobs become terminal."""
    async with app.state.db.read() as conn:
        rows = await fetch(
            conn,
            """
            SELECT a.attempt_id, a.snapshot_id, s.graph_json, a.target_node_id,
                   MAX(CASE WHEN j.snapshot_id=a.snapshot_id AND j.parent_job_id IS NULL
                            AND j.graph_node_id=a.target_node_id THEN j.state END),
                   COUNT(DISTINCT CASE WHEN j.parent_job_id IS NULL AND j.state='done' THEN j.graph_node_id END)
              FROM case_attempts a LEFT JOIN snapshots s ON s.snapshot_id=a.snapshot_id
              LEFT JOIN jobs j ON j.snapshot_id=a.snapshot_id OR j.job_id IN (
                  SELECT job_id FROM snapshot_jobs WHERE snapshot_id=a.snapshot_id
              )
             WHERE a.state='recovering' AND (? IS NULL OR a.workflow_id=?)
             GROUP BY a.attempt_id
             HAVING SUM(CASE WHEN j.state IN ('pending','assigned','running','orphaned') THEN 1 ELSE 0 END)=0
            """,
            (workflow_id, workflow_id),
        )
    if not rows:
        return

    async def write(conn):
        for aid, sid, graph_json, target, target_state, done in rows:
            complete = sid and done == len(
                active_task_node_ids(WorkflowGraph.model_validate_json(graph_json))
            )
            if target is not None:
                complete = target_state == "done"
            state = "done" if complete else "interrupted"
            if target_state in {"failed", "cancelled"}:
                state = target_state
            await conn.execute(
                "UPDATE case_attempts SET state=?,error=? WHERE attempt_id=? AND state='recovering'",
                (
                    state,
                    None if complete else "Gateway restarted before this attempt completed",
                    aid,
                ),
            )

    await app.state.db.write(write)


async def start_cases(app):
    async def write(conn):
        await conn.execute("UPDATE case_attempts SET state='recovering' WHERE state='running'")
        return await fetch(
            conn, "SELECT snapshot_id,case_id FROM snapshots WHERE case_id IS NOT NULL"
        )

    app.state.case_tasks = set()
    app.state.case_direct_claims = set()
    app.state.case_wake = asyncio.Event()
    app.state.hub.case_snapshots.update(await app.state.db.write(write))
    await reconcile(app)
    app.state.case_dispatcher = asyncio.create_task(
        dispatch_cases(app), name="hololab-case-dispatcher"
    )
    app.state.case_version_warmup = asyncio.create_task(
        _warm_case_version_cache(app), name="hololab-case-version-warmup"
    )


async def _warm_case_version_cache(app) -> None:
    """Preload the most recently active Case versions off the event loop after boot."""
    with suppress(Exception):
        async with app.state.db.read() as conn:
            rows = await fetch(
                conn,
                """
                SELECT v.version_id, v.definition_json
                  FROM case_versions v
                 ORDER BY COALESCE(
                     (SELECT MAX(a.created_ts) FROM case_attempts a
                       WHERE a.version_id=v.version_id AND a.snapshot_id IS NOT NULL),
                     v.created_ts
                 ) DESC
                 LIMIT 12
                """,
            )
        cache = _version_cache(app)
        for version_id, definition_json in rows:
            if version_id in cache:
                continue
            parsed = await to_thread.run_sync(WorkflowGraph.model_validate_json, definition_json)
            await to_thread.run_sync(_cache_case_version, app, version_id, parsed)


async def stop_cases(app):
    warmup = getattr(app.state, "case_version_warmup", None)
    if warmup is not None:
        warmup.cancel()
        with suppress(asyncio.CancelledError):
            await warmup
    dispatcher = getattr(app.state, "case_dispatcher", None)
    if dispatcher is not None:
        dispatcher.cancel()
        with suppress(asyncio.CancelledError):
            await dispatcher
    tasks = list(getattr(app.state, "case_tasks", ()))
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


# Membership includes inherited real jobs and the current snapshot's own jobs.
# Count a fan-out as one node, never as the number of shards.
ATTEMPT_COUNTS = """
    (SELECT COUNT(*) FROM snapshot_jobs sj JOIN jobs j USING (job_id)
     WHERE sj.snapshot_id=a.snapshot_id AND j.parent_job_id IS NULL),
    (SELECT COUNT(*) FROM case_inherited_nodes ci WHERE ci.snapshot_id=a.snapshot_id)
"""


def attempt_provenance(total, inherited, state):
    executed = total - inherited
    if inherited:
        provenance = "inherited" if state in ("done", "pending") and not executed else "mixed"
    else:
        provenance = "executed" if executed else None
    return {"executed_nodes": executed, "inherited_nodes": inherited, "provenance": provenance}


@router.get("")
async def get_cases(
    workflow_id: str,
    request: Request,
    all_versions: bool = False,
    include_archived: bool = False,
):
    app = request.app
    await draft_for(app, workflow_id)
    await reconcile(app, workflow_id)
    async with app.state.db.read() as conn:
        cases = await case_rows(conn, workflow_id, include_archived=include_archived)
        from hololab.gateway.if_selection_cache import load_workflow_if_selections

        if_selections = await load_workflow_if_selections(conn, workflow_id)
        versions = await fetch(
            conn,
            """
            WITH ordinary AS (
              SELECT snapshot_id, created_ts, favorite, note FROM snapshots
              WHERE workflow_id=? AND case_id IS NULL
            ), all_versions AS (
              SELECT snapshot_id AS id, created_ts, favorite, note, snapshot_id AS source
                FROM ordinary
              UNION ALL
              SELECT version_id, created_ts, favorite, NULL, NULL
                FROM case_versions WHERE workflow_id=?
                AND NOT EXISTS (SELECT 1 FROM ordinary WHERE snapshot_id=version_id)
            )
            SELECT id,created_ts,favorite,note,source FROM all_versions
            WHERE ? OR favorite OR id=(SELECT id FROM all_versions ORDER BY created_ts DESC,id DESC LIMIT 1)
            ORDER BY created_ts DESC,id DESC
            """,
            (workflow_id, workflow_id, all_versions),
        )
        attempts = await fetch(
            conn,
            f"""
            SELECT attempt_id,case_id,version_id,batch_id,case_revision,lineage_revision,
                   snapshot_id,state,error,created_ts,mode,target_node_id,snapshot_published,
                   {ATTEMPT_COUNTS}
            FROM case_attempt_revisions a WHERE workflow_id=?
            ORDER BY created_ts DESC,attempt_id DESC
            """,
            (workflow_id,),
        )
    return {
        "cases": cases,
        "versions": [
            {
                "version_id": vid,
                "created_ts": ts,
                "favorite": bool(star),
                "note": note,
                "snapshot_id": source,
            }
            for vid, ts, star, note, source in versions
        ],
        "attempts": [
            {
                "attempt_id": aid,
                "case_id": cid,
                "version_id": vid,
                "batch_id": batch,
                "case_revision": rev,
                "lineage_revision": lineage_rev,
                "snapshot_id": sid,
                "state": state,
                "error": error,
                "created_ts": ts,
                "mode": mode if target is None else "manual",
                "target_node_id": target,
                "snapshot_published": bool(published or sid),
                **attempt_provenance(total, inherited, state),
            }
            for aid, cid, vid, batch, rev, lineage_rev, sid, state, error, ts, mode, target, published, total, inherited in attempts
        ],
        "if_selections": if_selections,
    }


class CasePreviewOutput(BaseModel):
    job_id: str
    source_snapshot_id: str | None
    arrayed: bool
    outputs: dict[str, str]


def _resolve_case_preview_target(
    snap_graph: WorkflowGraph,
    node_id: str,
    *,
    draft_graph_obj: WorkflowGraph | None = None,
    routing_cache: list[Any] | None = None,
) -> tuple[str, str | None] | None:
    """Resolve a preview node ID to ``(producer_node_id, required_port_or_None)``.

    Executable nodes resolve directly to ``(node_id, None)`` so existing
    multi-port output selection stays unchanged. Cosmetic ``kind="view"``
    (``view_type="artifact-preview"``) nodes follow their single ``in`` edge
    backwards through portals and ``@builtin/if`` nodes strictly inside
    ``snap_graph`` using that snapshot's own frozen/resolved routing and
    variable values. If the view node did not yet exist in an older historical
    snapshot, only its ``in`` wire target is read from ``draft_graph_obj`` and
    then resolved strictly inside ``snap_graph``.
    """
    snap_nodes = {n.id: n for n in snap_graph.nodes}
    snap_node = snap_nodes.get(node_id)
    if snap_node is not None and snap_node.kind != "view":
        if snap_node.kind == "comment":
            return None
        return node_id, None

    if snap_node is not None:
        if snap_node.view_type != "artifact-preview":
            return None
        incoming = [e for e in snap_graph.edges if e.target == node_id and e.targetHandle == "in"]
        if len(incoming) != 1:
            return None
        start_node, start_port = incoming[0].source, incoming[0].sourceHandle
    else:
        if draft_graph_obj is None:
            return None
        draft_node = next((n for n in draft_graph_obj.nodes if n.id == node_id), None)
        if (
            draft_node is None
            or draft_node.kind != "view"
            or draft_node.view_type != "artifact-preview"
        ):
            return None
        incoming = [
            e for e in draft_graph_obj.edges if e.target == node_id and e.targetHandle == "in"
        ]
        if len(incoming) != 1:
            return None
        start_node, start_port = incoming[0].source, incoming[0].sourceHandle
        if start_node not in snap_nodes:
            return None

    if routing_cache is not None and routing_cache:
        routing = routing_cache[0]
    else:
        routing = with_all_if_decisions(
            snap_graph,
            resolve_graph_routing(snap_graph, use_frozen=True),
        )
        if routing_cache is not None:
            routing_cache.append(routing)

    resolved = resolve_effective_source(snap_graph, routing, start_node, start_port)
    if resolved is None:
        return None
    producer_id, producer_port = resolved
    producer = snap_nodes.get(producer_id)
    if (
        producer is None
        or producer.kind in ("view", "comment")
        or is_constant(producer)
        or is_portal(producer)
        or is_conditional(producer)
        or not producer_port
    ):
        return None
    return producer_id, producer_port


@router.get("/previews/{snapshot_id}")
async def get_case_preview_outputs(
    workflow_id: str,
    snapshot_id: str,
    request: Request,
    case_id: str,
    version_id: str,
    input_node: str | None = None,
    output_node: str | None = None,
) -> dict[Literal["input", "output"], CasePreviewOutput | None]:
    """Project only the marked nodes and their attributed parent outputs."""
    results = {}
    async with request.app.state.db.read() as conn:
        snapshots = await fetch(
            conn,
            """
            SELECT s.case_id,a.version_id,s.graph_json
            FROM snapshots s LEFT JOIN case_attempts a
              ON a.snapshot_id=s.snapshot_id AND a.workflow_id=s.workflow_id
              AND a.case_id=s.case_id
            WHERE s.snapshot_id=? AND s.workflow_id=?
            """,
            (snapshot_id, workflow_id),
        )
        if not snapshots or tuple(snapshots[0][:2]) != (case_id, version_id):
            raise HTTPException(404, "Snapshot does not belong to this Case and version")
        raw_graph_json = snapshots[0][2]
        raw_graph = json.loads(raw_graph_json) if raw_graph_json else {}
        raw_nodes = {
            n["id"]: n for n in raw_graph.get("nodes", ()) if isinstance(n, dict) and "id" in n
        }
        snap_graph: WorkflowGraph | None = None
        draft_graph_obj: WorkflowGraph | None = None
        draft_loaded = False
        routing_cache: list[Any] = []

        for role, node in (("input", input_node), ("output", output_node)):
            if not node:
                continue
            raw_node = raw_nodes.get(node)
            if raw_node is not None and raw_node.get("kind") not in ("view", "comment"):
                target_node_id, required_port = node, None
            else:
                if snap_graph is None:
                    try:
                        snap_graph = WorkflowGraph.model_validate(raw_graph)
                    except Exception:
                        results[role] = None
                        continue
                if raw_node is None and not draft_loaded:
                    draft_loaded = True
                    with suppress(Exception):
                        draft_row = await draft_for(request.app, workflow_id)
                        draft_graph_obj = draft_row.graph
                resolved = _resolve_case_preview_target(
                    snap_graph,
                    node,
                    draft_graph_obj=draft_graph_obj,
                    routing_cache=routing_cache,
                )
                if resolved is None:
                    results[role] = None
                    continue
                target_node_id, required_port = resolved

            rows = await fetch(
                conn,
                """
                SELECT j.job_id,j.state,COALESCE(ci.source_snapshot_id,j.snapshot_id),
                       j.expected_shards,j.reused_from_job_id
                FROM snapshot_jobs sj JOIN jobs j ON j.job_id=sj.job_id
                LEFT JOIN case_inherited_nodes ci
                  ON ci.snapshot_id=sj.snapshot_id AND ci.graph_node_id=sj.graph_node_id
                  AND ci.job_id=sj.job_id
                WHERE sj.snapshot_id=? AND sj.graph_node_id=? AND j.parent_job_id IS NULL
                  AND EXISTS (
                    SELECT 1 FROM snapshots s, json_each(s.graph_json, '$.nodes') n
                    WHERE s.snapshot_id=sj.snapshot_id AND json_extract(n.value, '$.id')=sj.graph_node_id
                  )
                ORDER BY j.created_ts DESC,j.job_id DESC LIMIT 1
                """,
                (snapshot_id, target_node_id),
            )
            if not rows or rows[0][1] != "done":
                results[role] = None
                continue
            job_id, _, source_id, shards, legacy_origin_id = rows[0]
            handles = await fetch(
                conn,
                """
                SELECT output_port_name,handle_id,deleted_ts FROM handles
                WHERE job_id=? AND output_port_name IS NOT NULL ORDER BY output_port_name
                """,
                (job_id,),
            )
            if not handles and legacy_origin_id:
                origin = await fetch(
                    conn, "SELECT snapshot_id FROM jobs WHERE job_id=?", (legacy_origin_id,)
                )
                if origin:
                    source_id = origin[0][0]
                    handles = await fetch(
                        conn,
                        """
                        SELECT output_port_name,handle_id,deleted_ts FROM handles
                        WHERE job_id=? AND output_port_name IS NOT NULL ORDER BY output_port_name
                        """,
                        (legacy_origin_id,),
                    )
            if required_port is not None and not any(
                port == required_port for port, _, _ in handles
            ):
                results[role] = None
                continue
            results[role] = CasePreviewOutput(
                job_id=job_id,
                source_snapshot_id=source_id if source_id != snapshot_id else None,
                arrayed=shards is not None,
                outputs={
                    port: handle
                    for port, handle, deleted in handles
                    if deleted is None and (required_port is None or port == required_port)
                },
            )
    return results


class CaseVersionAnnotation(BaseModel):
    favorite: bool


@router.patch("/versions/{version_id}")
async def annotate_case_version(
    workflow_id: str, version_id: str, body: CaseVersionAnnotation, request: Request
):
    async def write(conn):
        async with conn.execute(
            "UPDATE case_versions SET favorite=? WHERE workflow_id=? AND version_id=? RETURNING version_id",
            (body.favorite, workflow_id, version_id),
        ) as cursor:
            if await cursor.fetchone() is None:
                raise HTTPException(404, "Version not found")

    await request.app.state.db.write(write)
    return {"version_id": version_id, "favorite": body.favorite}


@router.get("/batches/{batch_id}")
async def get_batch(workflow_id: str, batch_id: uuid.UUID, request: Request):
    app = request.app
    await reconcile(app, workflow_id)
    async with app.state.db.read() as conn:
        rows = await fetch(
            conn,
            "SELECT attempts_json FROM case_batches WHERE workflow_id=? AND batch_id=?",
            (workflow_id, str(batch_id)),
        )
        if not rows:
            raise HTTPException(404, "Batch not found")
        entries = json.loads(rows[0][0])
        for entry in entries:
            attempts = await fetch(
                conn,
                f"""SELECT state,error,snapshot_id,case_revision,lineage_revision,values_json,mode,target_node_id, {ATTEMPT_COUNTS}
                    FROM case_attempt_revisions a WHERE attempt_id=?""",
                (entry["attempt_id"],),
            )
            (
                state,
                error,
                sid,
                revision,
                lineage_revision,
                values,
                mode,
                target,
                total,
                inherited,
            ) = attempts[0]
            entry.update(
                state=state,
                error=error,
                snapshot_id=sid,
                case_revision=revision,
                lineage_revision=lineage_revision,
                frozen_values=json.loads(values),
                mode=mode if target is None else "manual",
                target_node_id=target,
                **attempt_provenance(total, inherited, state),
            )
    return {"batch_id": batch_id, "attempts": entries}


@dataclass
class VersionDefinition:
    version_id: str
    graph: WorkflowGraph
    created_ts: float
    source_graph: WorkflowGraph | None = None
    binding_revision: int | None = None
    stored: bool = False
    catalog: list[dict] | None = None
    live_code_identities: dict[tuple[str, str | None, str | None, str | None], dict] | None = None
    pinned_base_version_id: str | None = None
    pinned_source_snapshot_id: str | None = None
    pinned_ancestor_job_ids: list[str] | None = None
    pinned_live_observations: dict[str, dict[str, Any]] | None = None


@dataclass(frozen=True)
class _CachedCaseVersion:
    recipe_key: str
    assignments: dict[str, str | None]
    sha256s: dict[str, str | None]
    graph: WorkflowGraph


_VERSION_CACHE_LIMIT = 64


def _version_cache(app) -> dict[str, _CachedCaseVersion]:
    cache = getattr(app.state, "case_version_cache", None)
    if cache is None:
        cache = {}
        app.state.case_version_cache = cache
    return cache


def _cache_case_version(app, version_id: str, graph: WorkflowGraph) -> _CachedCaseVersion:
    cache = _version_cache(app)
    existing = cache.get(version_id)
    if existing is not None:
        return existing
    record = _CachedCaseVersion(
        recipe_key=case_recipe_key(graph),
        assignments={node.id: node.assigned_node_id for node in graph.nodes},
        sha256s={
            node.id: (node.code_identity or {}).get("sha256")
            for node in graph.nodes
            if node.kind == "algorithm"
        },
        graph=graph,
    )
    if len(cache) >= _VERSION_CACHE_LIMIT:
        cache.pop(next(iter(cache)))
    cache[version_id] = record
    return record


def case_structural_recipe_key(graph):
    """Structural/param recipe key ignoring execution metadata (e.g. pinned identities)."""
    identity = graph.model_dump(
        mode="json",
        exclude={
            "execution": True,
            "variable_values": True,
            "case_preview_nodes": True,
            "nodes": {
                "__all__": {
                    "position",
                    "preview_open",
                    "comment",
                    "code_identity",
                    "assigned_node_id",
                }
            },
        },
    )
    return digest(identity)


def compute_case_version_id(workflow_id: str, definition: WorkflowGraph) -> str:
    """Deterministic content-addressed Case version ID."""
    identity = definition.model_dump(mode="json", exclude={"variable_values", "case_preview_nodes"})
    for node in identity["nodes"]:
        node["code_identity"] = (node.get("code_identity") or {}).get("sha256")
        node.pop("position", None)
        node.pop("preview_open", None)
    return digest([workflow_id, identity])


def case_recipe_key(graph):
    identity = graph.model_dump(
        mode="json",
        exclude={
            "variable_values": True,
            "case_preview_nodes": True,
            "nodes": {
                "__all__": {
                    "position",
                    "preview_open",
                    "comment",
                    "code_identity",
                    "assigned_node_id",
                }
            },
        },
    )
    return digest(identity)


async def reuse_case_definition(
    app,
    workflow_id,
    authored,
    definition,
    target,
    bindings,
    case_id,
    case_revision,
    *,
    active_values=None,
    reuse_pinned_head_if_unchanged: bool = False,
):
    """Reuse a frozen recipe only when the selected executable still matches."""
    from hololab.gateway.conditional import is_unselected_if_input_edge, resolve_target_routing

    routing = resolve_graph_routing(definition, variable_values=active_values)
    target_routing = (
        resolve_target_routing(
            definition, target, base_routing=routing, variable_values=active_values
        )
        if target in routing.inactive_nodes
        else routing
    )
    from hololab.gateway.portals import portal_virtual_links

    node_map = {n.id: n for n in definition.nodes}
    portal_links = portal_virtual_links(definition, node_by_id=node_map)
    wanted = next(node for node in definition.nodes if node.id == target)
    required = {target}
    while (
        expanded := (
            {
                edge.source
                for edge in definition.edges
                if edge.target in required
                and not is_unselected_if_input_edge(
                    definition, target_routing, edge, node_by_id=node_map
                )
            }
            | {src_id for src_id, dst_id in portal_links if dst_id in required}
        )
        - required
    ):
        required.update(expanded)
    explicit = {
        node.id: bindings.get(node.device) or node.assigned_node_id
        for node in authored.nodes
        if node.id in required
    }
    explicit[target] = wanted.assigned_node_id
    key = await to_thread.run_sync(case_recipe_key, definition)
    structural_key = await to_thread.run_sync(case_structural_recipe_key, definition)
    cache = _version_cache(app)
    from hololab.gateway.case_fork_sync import find_latest_case_parent

    async with app.state.db.read() as conn:
        rows = await fetch(
            conn,
            """
            SELECT v.version_id,v.created_ts FROM case_versions v
            WHERE v.workflow_id=?
            ORDER BY v.created_ts DESC LIMIT 16
        """,
            (workflow_id,),
        )
        latest_parent = (
            await find_latest_case_parent(
                conn,
                workflow_id=workflow_id,
                case_id=case_id,
                version_id="__reuse_head_check__",
                revision=str(case_revision or ""),
            )
            if case_id is not None and rows
            else None
        )
        for idx, (version_id, created_ts) in enumerate(rows):
            record = cache.get(version_id)
            if record is None:
                raw_rows = await fetch(
                    conn,
                    "SELECT definition_json FROM case_versions WHERE version_id=?",
                    (version_id,),
                )
                if not raw_rows:
                    continue
                parsed = await to_thread.run_sync(WorkflowGraph.model_validate_json, raw_rows[0][0])
                record = await to_thread.run_sync(_cache_case_version, app, version_id, parsed)
            is_pinned = bool((record.graph.execution or {}).get("pinned_upstream_identities"))
            is_reanchored = (
                isinstance((record.graph.execution or {}).get("version_reanchor"), dict)
                and record.graph.execution["version_reanchor"].get("kind")
                == "operator_multi_source_reanchor"
            )
            if idx == 0 and is_pinned:
                head_struct_key = await to_thread.run_sync(case_structural_recipe_key, record.graph)
                on_pinned_head = (
                    latest_parent is not None and latest_parent.version_id == version_id
                )
                if (
                    head_struct_key == structural_key
                    and on_pinned_head
                    and (reuse_pinned_head_if_unchanged or is_reanchored)
                ):
                    assignments_ok = not any(
                        node_id not in record.assignments or record.assignments[node_id] != worker
                        for node_id, worker in explicit.items()
                        if worker is not None
                    )
                    target_ok = wanted.kind != "algorithm" or (
                        record.sha256s.get(target) == (wanted.code_identity or {}).get("sha256")
                    )
                    if assignments_ok and target_ok:
                        return VersionDefinition(version_id, record.graph.model_copy(), created_ts)
                    # Never silently fall back past a pinned/reanchored head to an older unpinned version.
                    return None
                if is_reanchored:
                    # Never silently fall back past a reanchored head to a superseded older unpinned version (e.g. v102).
                    return None
                continue
            if record.recipe_key != key:
                continue
            if is_pinned:
                continue
            if any(
                node_id not in record.assignments or record.assignments[node_id] != worker
                for node_id, worker in explicit.items()
                if worker is not None
            ):
                continue
            if wanted.kind == "algorithm" and (
                record.sha256s.get(target) != (wanted.code_identity or {}).get("sha256")
            ):
                continue
            return VersionDefinition(version_id, record.graph.model_copy(), created_ts)
    return None


async def _guard_pinned_identity_drop(
    app,
    workflow_id: str,
    definition: WorkflowGraph,
    *,
    target: str | None,
) -> None:
    """Reject accidental silent dropping of pinned/retired identities from the head version."""
    from hololab.gateway.case_fork_sync import find_latest_case_parent, load_case_version_graph

    async with app.state.db.read() as conn:
        head_rows = await fetch(
            conn,
            "SELECT version_id FROM case_versions WHERE workflow_id=? "
            "ORDER BY created_ts DESC, version_id DESC LIMIT 1",
            (workflow_id,),
        )
        if not head_rows:
            return
        head_vid = head_rows[0][0]
        head_graph = await load_case_version_graph(conn, app, workflow_id, head_vid)
        if head_graph is None:
            return
        head_pinned = ((head_graph.execution or {}).get("pinned_upstream_identities") or {}).get(
            "nodes"
        )
        if not isinstance(head_pinned, dict) or not head_pinned:
            return
        cur_nodes = {n.id: n for n in definition.nodes if n.kind == "algorithm"}
        dropped_candidates: set[str] = set()
        for nid, meta in head_pinned.items():
            if nid == target or nid not in cur_nodes:
                continue
            pinned_sha = meta.get("pinned_code_sha256") if isinstance(meta, dict) else None
            if not isinstance(pinned_sha, str) or not pinned_sha:
                continue
            cur_sha = (cur_nodes[nid].code_identity or {}).get("sha256")
            if cur_sha != pinned_sha:
                dropped_candidates.add(nid)
        if not dropped_candidates:
            return
        # Confirm at least one active Case on head_vid has completed jobs for these nodes.
        active_cases = await case_rows(conn, workflow_id, include_archived=False)
        affected_cases: set[str] = set()
        affected_nodes: set[str] = set()
        ph = ",".join("?" for _ in dropped_candidates)
        for crow in active_cases:
            cid = crow["case_id"]
            lp = await find_latest_case_parent(
                conn,
                workflow_id=workflow_id,
                case_id=cid,
                version_id="__pin_drop_guard__",
                revision=str(crow["revision"]),
            )
            if lp is None or lp.version_id != head_vid:
                continue
            hit = await fetch(
                conn,
                f"SELECT DISTINCT sj.graph_node_id FROM snapshot_jobs sj "
                f"JOIN jobs j ON j.job_id=sj.job_id "
                f"WHERE sj.snapshot_id=? AND j.parent_job_id IS NULL AND j.state='done' "
                f"AND sj.graph_node_id IN ({ph})",
                (lp.snapshot_id, *sorted(dropped_candidates)),
            )
            if hit:
                affected_cases.add(cid)
                affected_nodes.update(r[0] for r in hit)
        if affected_nodes:
            raise HTTPException(
                409,
                detail={
                    "code": "pinned_identity_drop_risk",
                    "message": (
                        f"Creating a new unpinned version would drop historical pinned code "
                        f"identities on {len(affected_nodes)} node(s) affecting "
                        f"{len(affected_cases)} active Case(s) from head version {head_vid}."
                    ),
                    "base_version_id": head_vid,
                    "affected_node_ids": sorted(affected_nodes),
                    "affected_case_count": len(affected_cases),
                    "hint": (
                        "Pass inherit_unrun_identities_from_version_id=<base_version_id> and "
                        "preserve_unrun_sibling_identities=true to preserve historical inheritance, "
                        "or set allow_drop_pinned_identities=true to discard it explicitly."
                    ),
                },
            )


async def _resolve_pinned_upstream_identities(
    app,
    workflow_id: str,
    definition: WorkflowGraph,
    *,
    target: str,
    case_id: str,
    case_revision: str | None,
    case_values: dict | None,
    base_version_id: str,
    source_snapshot_id: str | None = None,
    device_bindings: dict[str, str] | None = None,
) -> tuple[dict[str, dict[str, Any]], str, list[str]]:
    """Verify and collect untouched upstream identities from a base version.

    Strictly fail-closed:
    - ``base_version_id`` must belong to ``workflow_id``.
    - ``case_id`` must have no active run across versions, and its latest
      published snapshot must be on ``base_version_id`` (matching
      ``source_snapshot_id`` when provided).
    - Every active upstream task ancestor of ``target`` (never ``target``
      itself) must match ``base_version_id`` on recipe, params, bindings,
      inputs, IF routing, Case values, and ``recipe_dependencies`` hash locks,
      AND have a real, non-deleted, completed job in that Case's snapshot with
      matching recorded ``job_code_identities``.
    - Any ineligible ancestor propagates failure transitively downstream and
      rejects the request synchronously with 409 before writing any
      ``case_versions`` row.
    """
    from hololab.gateway.artifact_lifecycle import (
        validate_input_references,
        validate_job_references,
    )
    from hololab.gateway.case_fork_sync import (
        _effective_node_params,
        _parse_values_json,
        expected_nodes_map,
        find_latest_case_parent,
        invalidated_nodes_between_states,
        load_case_version_graph,
    )
    from hololab.gateway.case_lineage import parse_code_identity_sha256
    from hololab.gateway.case_node_run import load_parent_members
    from hololab.gateway.conditional import (
        downstream_closures_within_branches,
        is_unselected_if_input_edge,
        resolve_target_routing,
    )
    from hololab.gateway.portals import portal_virtual_links
    from hololab.package_identity import package_key

    effective_values = dict(case_values or {})
    routing = resolve_graph_routing(definition, variable_values=effective_values)
    target_routing = (
        resolve_target_routing(
            definition, target, base_routing=routing, variable_values=effective_values
        )
        if target in routing.inactive_nodes
        else routing
    )
    node_map = {n.id: n for n in definition.nodes}
    portal_links = portal_virtual_links(definition, node_by_id=node_map)
    closure = {target}
    while (
        expanded := (
            {
                edge.source
                for edge in definition.edges
                if edge.target in closure
                and not is_unselected_if_input_edge(
                    definition, target_routing, edge, node_by_id=node_map
                )
            }
            | {src_id for src_id, dst_id in portal_links if dst_id in closure}
        )
        - closure
    ):
        closure.update(expanded)
    ancestors = closure - {target}
    ancestor_tasks = {nid for nid in ancestors if nid in node_map and is_task_node(node_map[nid])}
    if not ancestor_tasks:
        raise HTTPException(
            422,
            f"Target node {target!r} has no upstream task ancestors to inherit from base version {base_version_id}",
        )

    recipe_expected_hashes = {
        package_key(dep["name"], dep["version"]): dep["hash"]
        for dep in (definition.recipe_dependencies or [])
        if isinstance(dep, dict) and dep.get("name") and dep.get("version") and dep.get("hash")
    }

    async with app.state.db.read() as conn:
        base_graph = await load_case_version_graph(conn, app, workflow_id, base_version_id)
        if base_graph is None:
            raise HTTPException(404, "Base version not found")

        if source_snapshot_id is not None:
            snap_rows = await fetch(
                conn,
                "SELECT workflow_id, case_id FROM snapshots WHERE snapshot_id=?",
                (source_snapshot_id,),
            )
            if not snap_rows or tuple(snap_rows[0]) != (workflow_id, case_id):
                raise HTTPException(404, "Source snapshot not found for this Case")

        active_any_version = await fetch(
            conn,
            "SELECT attempt_id, version_id FROM case_attempts WHERE workflow_id=? AND case_id=? "
            "AND state IN ('queued','running','recovering') LIMIT 1",
            (workflow_id, case_id),
        )
        if active_any_version:
            raise HTTPException(
                409,
                f"Case {case_id!r} still has an active run (version {active_any_version[0][1]})",
            )

        # Resolve this Case's latest published snapshot across all versions.
        latest_parent = await find_latest_case_parent(
            conn,
            workflow_id=workflow_id,
            case_id=case_id,
            version_id="__new_pinned_version__",
            revision=case_revision if case_revision is not None else "",
        )
        if latest_parent is None or latest_parent.version_id != base_version_id:
            if latest_parent is None:
                raise HTTPException(
                    409,
                    f"Case {case_id!r} has no published snapshot on base version {base_version_id}",
                )
            raise HTTPException(
                409,
                f"Case {case_id!r} latest published snapshot is on version "
                f"{latest_parent.version_id}, not requested base version {base_version_id}",
            )
        if source_snapshot_id is not None and latest_parent.snapshot_id != source_snapshot_id:
            raise HTTPException(
                409,
                f"Source snapshot {source_snapshot_id} is not the latest published snapshot "
                f"({latest_parent.snapshot_id}) for Case {case_id!r}",
            )

        parent_values = _parse_values_json(latest_parent.values_json)
        base_nodes = {n.id: n for n in base_graph.nodes}
        bindings_map = device_bindings or {}

        def _assignment_compatible(cur_node, old_node) -> bool:
            if cur_node.device != old_node.device:
                return False
            bound_dev = bindings_map.get(cur_node.device)
            if bound_dev is not None and bound_dev != old_node.assigned_node_id:
                return False
            if cur_node.assigned_node_id is None:
                return bool(old_node.assigned_node_id)
            return cur_node.assigned_node_id == old_node.assigned_node_id

        cmp_graph = definition.model_copy(deep=True)
        for node in cmp_graph.nodes:
            if node.id not in ancestors or node.kind != "algorithm":
                continue
            old_node = base_nodes.get(node.id)
            if (
                old_node is not None
                and old_node.kind == "algorithm"
                and old_node.algorithm_name == node.algorithm_name
                and old_node.algorithm_version == node.algorithm_version
                and _assignment_compatible(node, old_node)
                and (old_node.code_identity or {}).get("sha256")
            ):
                node.code_identity = copy.deepcopy(old_node.code_identity)
                if node.assigned_node_id is None:
                    node.assigned_node_id = old_node.assigned_node_id

        non_code_invalidated = await to_thread.run_sync(
            lambda: invalidated_nodes_between_states(
                cmp_graph,
                effective_values,
                base_graph,
                parent_values,
                fail_closed_on_missing_parent_values=True,
            )
        )

        parent_revisions = {
            r
            for r in (latest_parent.case_revision, latest_parent.lineage_revision, case_revision)
            if r is not None
        }
        latest_members = await load_parent_members(
            conn,
            workflow_id=workflow_id,
            case_id=case_id,
            version=latest_parent.version_id,
            parent=latest_parent.snapshot_id,
            parent_mode=latest_parent.mode,
            parent_target_node_id=latest_parent.target_node_id,
            parent_revisions=parent_revisions,
            expected_nodes=expected_nodes_map(base_graph),
        )

        candidate_task_ids = [
            nid
            for nid in sorted(ancestor_tasks)
            if nid not in non_code_invalidated
            and nid in base_nodes
            and latest_members.get(nid, (None, None, None, False))[3]
        ]
        job_ids = [latest_members[nid][0] for nid in candidate_task_ids]
        recorded_shas: dict[str, str | None] = {}
        recorded_params: dict[str, dict | None] = {}
        if job_ids:
            placeholders = ",".join("?" for _ in job_ids)
            for jid, rec_json in await fetch(
                conn,
                f"SELECT job_id, record_json FROM job_code_identities WHERE job_id IN ({placeholders})",
                tuple(job_ids),
            ):
                recorded_shas[jid] = parse_code_identity_sha256(rec_json)
            for jid, raw_params in await fetch(
                conn,
                f"SELECT job_id, params_json FROM jobs WHERE job_id IN ({placeholders})",
                tuple(job_ids),
            ):
                recorded_params[jid] = _parse_values_json(raw_params)

        verified_tasks: dict[str, str] = {}
        pinned: dict[str, dict[str, Any]] = {}
        ineligible_reasons: dict[str, str] = {}
        for nid in sorted(ancestor_tasks):
            if nid in non_code_invalidated:
                ineligible_reasons[nid] = "node or upstream recipe/params/Case values changed"
                continue
            if nid not in base_nodes:
                ineligible_reasons[nid] = "node missing from base version"
                continue
            member = latest_members.get(nid)
            if not member or not member[3]:
                ineligible_reasons[nid] = "no valid completed job in base snapshot"
                continue
            job_id, origin_snap, origin_ver, _ = member
            cur_node = node_map[nid]
            old_node = base_nodes[nid]
            if cur_node.kind == "algorithm":
                base_ci = old_node.code_identity or {}
                base_sha = base_ci.get("sha256")
                if (
                    old_node.kind != "algorithm"
                    or old_node.algorithm_name != cur_node.algorithm_name
                    or old_node.algorithm_version != cur_node.algorithm_version
                    or not _assignment_compatible(cur_node, old_node)
                    or not isinstance(base_sha, str)
                    or not base_sha
                ):
                    ineligible_reasons[nid] = "algorithm/device/base code identity mismatch"
                    continue
                expected_dep_hash = recipe_expected_hashes.get(
                    package_key(cur_node.algorithm_name, cur_node.algorithm_version)
                )
                if expected_dep_hash and base_sha != expected_dep_hash:
                    ineligible_reasons[nid] = (
                        f"base code identity {base_sha[:12]} violates draft recipe_dependencies hash "
                        f"{expected_dep_hash[:12]}"
                    )
                    continue
                if recorded_shas.get(job_id) != base_sha:
                    ineligible_reasons[nid] = (
                        "job_code_identities missing or mismatched against base version"
                    )
                    continue
                frozen_params = recorded_params.get(job_id)
                if frozen_params:
                    cur_effective = _effective_node_params(cur_node, definition, effective_values)
                    if any(
                        param in frozen_params and digest(frozen_params.get(param)) != digest(val)
                        for param, val in cur_effective.items()
                    ):
                        ineligible_reasons[nid] = "recorded job params differ from effective params"
                        continue
            elif cur_node.kind == "intrinsic":
                if old_node.kind != "intrinsic" or old_node.operation != cur_node.operation:
                    ineligible_reasons[nid] = "intrinsic operation mismatch"
                    continue
            else:
                ineligible_reasons[nid] = f"unsupported upstream node kind {cur_node.kind!r}"
                continue

            handle_rows = await fetch(
                conn,
                "SELECT handle_id FROM handles WHERE job_id=? AND output_port_name IS NOT NULL AND deleted_ts IS NULL",
                (job_id,),
            )
            if not handle_rows:
                ineligible_reasons[nid] = "no intact output handles"
                continue
            await validate_job_references(conn, [job_id])
            await validate_input_references(conn, [r[0] for r in handle_rows])

            verified_tasks[nid] = job_id
            if cur_node.kind == "algorithm":
                pinned[nid] = {
                    "code_identity": copy.deepcopy(old_node.code_identity),
                    "pinned_code_sha256": old_node.code_identity["sha256"],
                    "algorithm_name": cur_node.algorithm_name,
                    "algorithm_version": cur_node.algorithm_version,
                    "assigned_node_id": cur_node.assigned_node_id or old_node.assigned_node_id,
                    "source_job_id": job_id,
                    "source_snapshot_id": latest_parent.snapshot_id,
                    "source_version_id": latest_parent.version_id,
                    "origin_snapshot_id": origin_snap,
                    "origin_version_id": origin_ver,
                }

        # Propagate any ancestor failure transitively downstream along active
        # edges so no downstream node can bypass a broken/unverified ancestor.
        ineligible_roots = (ancestor_tasks - set(verified_tasks)) | (
            non_code_invalidated & ancestors
        )
        if ineligible_roots:
            propagated = ineligible_roots | downstream_closures_within_branches(
                definition, ineligible_roots, target_routing
            )
            for nid in propagated:
                pinned.pop(nid, None)
                verified_tasks.pop(nid, None)
            sample = ", ".join(
                f"{nid} ({ineligible_reasons.get(nid, 'invalidated')})"
                for nid in sorted(ineligible_roots)[:3]
            )
            raise HTTPException(
                409,
                f"Cannot inherit upstream from base version {base_version_id} for Case {case_id!r}: "
                f"{sample}",
            )

        # Require every direct non-constant upstream input of target to have an
        # intact verified output handle in latest_parent.
        incoming = [edge for edge in definition.edges if edge.target == target]
        for edge in incoming:
            resolved = resolve_effective_source(
                definition, target_routing, edge.source, edge.sourceHandle
            )
            if resolved is None:
                raise HTTPException(
                    422,
                    f"Target node {target!r} input {edge.targetHandle!r} cannot resolve an active upstream source",
                )
            real_src, real_port = resolved
            src_node = node_map.get(real_src)
            if src_node is None or is_constant(src_node):
                continue
            if real_src not in verified_tasks:
                raise HTTPException(
                    409,
                    f"Upstream node {real_src!r} is not eligible to inherit from base version "
                    f"{base_version_id} for Case {case_id!r} (missing, invalidated, or changed)",
                )
            port_rows = await fetch(
                conn,
                "SELECT handle_id FROM handles WHERE job_id=? AND output_port_name=? AND deleted_ts IS NULL",
                (verified_tasks[real_src], real_port),
            )
            if len(port_rows) != 1:
                raise HTTPException(
                    409,
                    f"Upstream node {real_src!r} port {real_port!r} has no intact artifact in "
                    f"snapshot {latest_parent.snapshot_id}",
                )

    return pinned, latest_parent.snapshot_id, sorted(set(verified_tasks.values()))


async def _resolve_pinned_sibling_identities(
    app,
    workflow_id: str,
    definition: WorkflowGraph,
    *,
    target: str,
    case_values: dict | None,
    base_version_id: str,
    device_bindings: dict[str, str] | None = None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Verify and collect untouched non-ancestor sibling node identities from a base version.

    Strictly fail-closed & non-fabricating:
    - Never touches ``target`` or ``target``'s upstream ancestors (those remain
      exclusively governed by ``_resolve_pinned_upstream_identities``).
    - Any node with structural/param/binding/wiring/device/hash-lock changes
      between ``base_version_id`` and ``definition`` — plus all of its
      transitive downstream nodes — is immediately disqualified from pinning.
    - Every remaining candidate sibling algorithm node MUST be backed by at
      least one real, completed, un-invalidated job in a non-archived Case's
      latest published snapshot on ``base_version_id`` whose recorded
      ``job_code_identities`` matches ``base_version_id``'s frozen SHA, whose
      recorded params match that Case's effective params, and whose output
      handles remain intact on disk/DB.
    - Nodes with zero verified active completed jobs on ``base_version_id`` are
      NEVER pinned (zero fabricated historical identity).
    """
    from hololab.gateway.artifact_lifecycle import (
        validate_input_references,
        validate_job_references,
    )
    from hololab.gateway.case_fork_sync import (
        _effective_node_params,
        _parse_values_json,
        expected_nodes_map,
        find_latest_case_parent,
        invalidated_nodes_between_states,
        load_case_version_graph,
    )
    from hololab.gateway.case_lineage import parse_code_identity_sha256
    from hololab.gateway.case_node_run import load_parent_members
    from hololab.gateway.conditional import (
        is_unselected_if_input_edge,
        resolve_target_routing,
    )
    from hololab.gateway.portals import portal_virtual_links, semantic_incoming_edge_tuple
    from hololab.gateway.preparation import semantic_node
    from hololab.package_identity import package_key

    effective_values = dict(case_values or {})
    routing = resolve_graph_routing(definition, variable_values=effective_values)
    target_routing = (
        resolve_target_routing(
            definition, target, base_routing=routing, variable_values=effective_values
        )
        if target in routing.inactive_nodes
        else routing
    )
    node_map = {n.id: n for n in definition.nodes}
    portal_links = portal_virtual_links(definition, node_by_id=node_map)
    excluded = {target}
    while (
        expanded := (
            {
                edge.source
                for edge in definition.edges
                if edge.target in excluded
                and not is_unselected_if_input_edge(
                    definition, target_routing, edge, node_by_id=node_map
                )
            }
            | {src_id for src_id, dst_id in portal_links if dst_id in excluded}
        )
        - excluded
    ):
        excluded.update(expanded)

    sibling_alg_ids = [
        n.id for n in definition.nodes if n.kind == "algorithm" and n.id not in excluded
    ]
    if not sibling_alg_ids:
        return {}, []

    recipe_expected_hashes = {
        package_key(dep["name"], dep["version"]): dep["hash"]
        for dep in (definition.recipe_dependencies or [])
        if isinstance(dep, dict) and dep.get("name") and dep.get("version") and dep.get("hash")
    }
    bindings_map = device_bindings or {}

    async with app.state.db.read() as conn:
        base_graph = await load_case_version_graph(conn, app, workflow_id, base_version_id)
        if base_graph is None:
            raise HTTPException(404, "Base version not found")

        cosmetic = {"view", "comment"}
        cur_nodes = {
            n.id: n for n in definition.nodes if n.kind not in cosmetic and not is_portal(n)
        }
        base_nodes = {
            n.id: n for n in base_graph.nodes if n.kind not in cosmetic and not is_portal(n)
        }

        def _assignment_compatible(cur_node, old_node) -> bool:
            if cur_node.device != old_node.device:
                return False
            bound_dev = bindings_map.get(cur_node.device)
            if bound_dev is not None and bound_dev != old_node.assigned_node_id:
                return False
            if cur_node.assigned_node_id is None:
                return bool(old_node.assigned_node_id)
            return cur_node.assigned_node_id == old_node.assigned_node_id

        def _incoming_all(graph: WorkflowGraph, valid_ids: set[str]) -> dict[str, list[tuple]]:
            g_map = {n.id: n for n in graph.nodes}
            result: dict[str, list[tuple]] = {}
            for edge in graph.edges:
                if edge.target not in valid_ids:
                    continue
                src_id, src_port, tgt_port = semantic_incoming_edge_tuple(
                    graph, edge, node_by_id=g_map
                )
                if src_id in valid_ids or src_id.startswith("__unresolved_portal__:"):
                    result.setdefault(edge.target, []).append((src_id, src_port, tgt_port))
            return {nid: sorted(edges) for nid, edges in result.items()}

        def _downstream_all(graph: WorkflowGraph, roots: set[str]) -> set[str]:
            if not roots:
                return set()
            g_map = {n.id: n for n in graph.nodes}
            p_links = portal_virtual_links(graph, node_by_id=g_map)
            adj: dict[str, set[str]] = {}
            for edge in graph.edges:
                adj.setdefault(edge.source, set()).add(edge.target)
            for src_id, dst_id in p_links:
                adj.setdefault(src_id, set()).add(dst_id)
            visited = set(roots)
            stack = list(roots)
            while stack:
                cur = stack.pop()
                for nxt in adj.get(cur, ()):
                    if nxt not in visited:
                        visited.add(nxt)
                        stack.append(nxt)
            return visited

        cur_in = _incoming_all(definition, set(cur_nodes))
        base_in = _incoming_all(base_graph, set(base_nodes))
        changed_roots: set[str] = set(cur_nodes) ^ set(base_nodes)
        for nid in cur_nodes.keys() & base_nodes.keys():
            cur_n = cur_nodes[nid]
            old_n = base_nodes[nid]
            if cur_in.get(nid) != base_in.get(nid):
                changed_roots.add(nid)
                continue
            if (cur_n.param_bindings or {}) != (old_n.param_bindings or {}):
                changed_roots.add(nid)
                continue
            var_decl_changed = False
            for var_name in (cur_n.param_bindings or {}).values():
                cur_decl = definition.variables.get(var_name)
                old_decl = base_graph.variables.get(var_name)
                if (
                    cur_decl is None
                    or old_decl is None
                    or cur_decl.type != old_decl.type
                    or case_variable_key(var_name, cur_decl)
                    != case_variable_key(var_name, old_decl)
                ):
                    var_decl_changed = True
                    break
            if var_decl_changed:
                changed_roots.add(nid)
                continue
            if cur_n.kind == "algorithm":
                base_sha = (old_n.code_identity or {}).get("sha256")
                if (
                    old_n.kind != "algorithm"
                    or old_n.algorithm_name != cur_n.algorithm_name
                    or old_n.algorithm_version != cur_n.algorithm_version
                    or not _assignment_compatible(cur_n, old_n)
                    or not isinstance(base_sha, str)
                    or not base_sha
                ):
                    changed_roots.add(nid)
                    continue
                expected_dep_hash = recipe_expected_hashes.get(
                    package_key(cur_n.algorithm_name, cur_n.algorithm_version)
                )
                if expected_dep_hash and base_sha != expected_dep_hash:
                    changed_roots.add(nid)
                    continue
                cur_cmp = (
                    cur_n.model_copy(update={"assigned_node_id": old_n.assigned_node_id})
                    if cur_n.assigned_node_id is None
                    else cur_n
                )
                if digest(semantic_node(cur_cmp)) != digest(semantic_node(old_n)):
                    changed_roots.add(nid)
                    continue
            else:
                if digest(semantic_node(cur_n)) != digest(semantic_node(old_n)):
                    changed_roots.add(nid)
                    continue

        structurally_disqualified = _downstream_all(definition, changed_roots) | _downstream_all(
            base_graph, changed_roots
        )
        candidate_ids = [
            nid for nid in sorted(sibling_alg_ids) if nid not in structurally_disqualified
        ]
        if not candidate_ids:
            return {}, []

        # Build a comparison graph carrying base code_identity (and historical
        # assigned_node_id for retired packs) ONLY on structurally unchanged
        # algorithm nodes so per-Case non-code invalidation runs cleanly.
        cmp_graph = definition.model_copy(deep=True)
        for node in cmp_graph.nodes:
            if node.id in structurally_disqualified or node.kind != "algorithm":
                continue
            old_node = base_nodes.get(node.id)
            if (
                old_node is not None
                and old_node.kind == "algorithm"
                and old_node.algorithm_name == node.algorithm_name
                and old_node.algorithm_version == node.algorithm_version
                and _assignment_compatible(node, old_node)
                and (old_node.code_identity or {}).get("sha256")
            ):
                node.code_identity = copy.deepcopy(old_node.code_identity)
                if node.assigned_node_id is None:
                    node.assigned_node_id = old_node.assigned_node_id

        base_expected = expected_nodes_map(base_graph)
        all_active_cases = await case_rows(conn, workflow_id, include_archived=False)
        remaining = set(candidate_ids)
        pinned_siblings: dict[str, dict[str, Any]] = {}
        backing_job_ids: list[str] = []

        for case_row in all_active_cases:
            if not remaining:
                break
            cid = case_row["case_id"]
            rev = str(case_row["revision"])
            c_parent = await find_latest_case_parent(
                conn,
                workflow_id=workflow_id,
                case_id=cid,
                version_id="__new_pinned_version__",
                revision=rev,
            )
            if c_parent is None or c_parent.version_id != base_version_id:
                continue
            overrides = case_row.get("values") or {}
            c_values: dict[str, Any] = {}
            for name, declaration in definition.variables.items():
                key = case_variable_key(name, declaration)
                if key in overrides:
                    c_values[name] = copy.deepcopy(overrides[key])
            c_parent_values = _parse_values_json(c_parent.values_json)
            c_invalidated = await to_thread.run_sync(
                lambda cv=c_values, pv=c_parent_values: invalidated_nodes_between_states(
                    cmp_graph,
                    cv,
                    base_graph,
                    pv,
                    fail_closed_on_missing_parent_values=True,
                )
            )
            c_revs = {
                r for r in (c_parent.case_revision, c_parent.lineage_revision, rev) if r is not None
            }
            c_members = await load_parent_members(
                conn,
                workflow_id=workflow_id,
                case_id=cid,
                version=c_parent.version_id,
                parent=c_parent.snapshot_id,
                parent_mode=c_parent.mode,
                parent_target_node_id=c_parent.target_node_id,
                parent_revisions=c_revs,
                expected_nodes=base_expected,
            )
            c_cands = [
                nid
                for nid in sorted(remaining)
                if nid not in c_invalidated and c_members.get(nid, (None, None, None, False))[3]
            ]
            if not c_cands:
                continue
            c_routing = with_all_if_decisions(
                definition,
                resolve_graph_routing(definition, variable_values=c_values),
                variable_values=c_values,
            )
            # Collect EVERY active non-constant task ancestor of each candidate
            # (including shared upstream ancestors in ``excluded``, e.g. ``src``)
            # so code identity, params, handles, and references are verified
            # uniformly across the entire dependency chain and any failure
            # propagates strictly downstream (never pinning a sibling below an
            # unverified or tampered ancestor).
            anc_by_cand: dict[str, set[str]] = {}
            needed_tasks: set[str] = set()
            for nid in c_cands:
                anc = {nid}
                while (
                    more := (
                        {
                            edge.source
                            for edge in definition.edges
                            if edge.target in anc
                            and not is_unselected_if_input_edge(
                                definition, c_routing, edge, node_by_id=node_map
                            )
                        }
                        | {src_id for src_id, dst_id in portal_links if dst_id in anc}
                    )
                    - anc
                ):
                    anc.update(more)
                anc.discard(nid)
                task_anc = {
                    aid
                    for aid in anc
                    if (an := node_map.get(aid)) is not None
                    and is_task_node(an)
                    and not is_constant(an)
                }
                anc_by_cand[nid] = task_anc
                needed_tasks.add(nid)
                needed_tasks.update(task_anc)

            member_job_ids = sorted(
                {
                    c_members[tid][0]
                    for tid in needed_tasks
                    if c_members.get(tid, (None, None, None, False))[3]
                }
            )
            rec_shas: dict[str, str | None] = {}
            rec_params: dict[str, dict | None] = {}
            handles_by_job: dict[str, list[str]] = {}
            if member_job_ids:
                placeholders = ",".join("?" for _ in member_job_ids)
                for jid, rec_json in await fetch(
                    conn,
                    f"SELECT job_id, record_json FROM job_code_identities WHERE job_id IN ({placeholders})",
                    tuple(member_job_ids),
                ):
                    rec_shas[jid] = parse_code_identity_sha256(rec_json)
                for jid, raw_params in await fetch(
                    conn,
                    f"SELECT job_id, params_json FROM jobs WHERE job_id IN ({placeholders})",
                    tuple(member_job_ids),
                ):
                    rec_params[jid] = _parse_values_json(raw_params)
                for jid, hid in await fetch(
                    conn,
                    f"SELECT job_id, handle_id FROM handles WHERE job_id IN ({placeholders}) "
                    "AND output_port_name IS NOT NULL AND deleted_ts IS NULL",
                    tuple(member_job_ids),
                ):
                    handles_by_job.setdefault(jid, []).append(hid)

            case_verified_tasks: dict[str, str] = {}
            for tid in sorted(needed_tasks):
                if tid in c_invalidated or tid not in base_nodes:
                    continue
                member = c_members.get(tid)
                if not member or not member[3]:
                    continue
                job_id = member[0]
                cur_n = node_map[tid]
                old_n = base_nodes[tid]
                if cur_n.kind == "algorithm":
                    base_sha = (old_n.code_identity or {}).get("sha256")
                    if (
                        old_n.kind != "algorithm"
                        or old_n.algorithm_name != cur_n.algorithm_name
                        or old_n.algorithm_version != cur_n.algorithm_version
                        or not isinstance(base_sha, str)
                        or not base_sha
                        or rec_shas.get(job_id) != base_sha
                    ):
                        continue
                elif cur_n.kind == "intrinsic":
                    if old_n.kind != "intrinsic" or old_n.operation != cur_n.operation:
                        continue
                else:
                    continue
                frozen_params = rec_params.get(job_id)
                if frozen_params:
                    cur_effective = _effective_node_params(cur_n, definition, c_values)
                    if any(
                        param in frozen_params and digest(frozen_params.get(param)) != digest(val)
                        for param, val in cur_effective.items()
                    ):
                        continue
                out_handles = handles_by_job.get(job_id)
                if not out_handles:
                    continue
                try:
                    await validate_job_references(conn, [job_id])
                    await validate_input_references(conn, out_handles)
                except HTTPException:
                    continue
                case_verified_tasks[tid] = job_id

            for nid in c_cands:
                if nid not in case_verified_tasks:
                    continue
                if any(aid not in case_verified_tasks for aid in anc_by_cand[nid]):
                    continue
                cur_n = node_map[nid]
                old_n = base_nodes[nid]
                base_sha = old_n.code_identity["sha256"]
                job_id = case_verified_tasks[nid]
                pinned_siblings[nid] = {
                    "code_identity": copy.deepcopy(old_n.code_identity),
                    "pinned_code_sha256": base_sha,
                    "algorithm_name": cur_n.algorithm_name,
                    "algorithm_version": cur_n.algorithm_version,
                    "assigned_node_id": cur_n.assigned_node_id or old_n.assigned_node_id,
                    "scope": "sibling",
                    "backing_case_id": cid,
                    "backing_job_id": job_id,
                }
                backing_job_ids.append(job_id)
                for aid in anc_by_cand[nid]:
                    backing_job_ids.append(case_verified_tasks[aid])
                remaining.discard(nid)

    return pinned_siblings, sorted(set(backing_job_ids))


async def capture_optional_case_identities(
    app,
    definition,
    target,
    *,
    pinned_identities: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    # Collect verified code identities for every online algorithm group so a
    # fresh Case version stays complete and deterministic across all its nodes.
    # Deterministic per-pack unavailability (offline node, missing pack, or
    # unsatisfied environment on an unrelated slot) leaves only that slot
    # unrecorded (and therefore never runnable unverified). Transient timeouts
    # or transport drops are NEVER swallowed into a truncated split version.
    from collections import defaultdict

    from hololab.package_identity import package_key

    pinned = pinned_identities or {}
    # Restore historical compute-node assignment on pinned nodes whose Pack
    # version has been retired/bumped so probing observes deterministic
    # unavailability and the frozen version keeps semantic node continuity.
    for node in definition.nodes:
        if (
            node.id in pinned
            and node.kind == "algorithm"
            and node.assigned_node_id is None
            and pinned[node.id].get("assigned_node_id")
        ):
            node.assigned_node_id = pinned[node.id]["assigned_node_id"]
    get_session = getattr(app.state.registry, "get_session", None)
    groups = defaultdict(list)
    for node in definition.nodes:
        if node.kind == "algorithm" and node.assigned_node_id:
            groups[
                (node.assigned_node_id, *package_key(node.algorithm_name, node.algorithm_version))
            ].append(node)
    semaphore = asyncio.Semaphore(OPTIONAL_IDENTITY_CONCURRENCY)
    transient_failures: list[str] = []
    probe_result_by_group: dict[tuple, tuple[str, str | None]] = {}

    async def collect(group_key, nodes):
        representative = next((node for node in nodes if node.id == target), None)
        if representative is None:
            representative = next((node for node in nodes if node.id not in pinned), nodes[0])
        group_has_unpinned = any(node.id not in pinned for node in nodes)
        if representative.id != target:
            if callable(get_session) and get_session(representative.assigned_node_id) is None:
                probe_result_by_group[group_key] = ("offline", None)
                return
            async with semaphore:
                try:
                    async with asyncio.timeout(OPTIONAL_IDENTITY_TIMEOUT_S):
                        await capture_code_identities(app, definition, required={representative.id})
                except ValueError:
                    # Deterministic unavailability (e.g. retired pack or unsatisfied env on an unrelated node).
                    probe_result_by_group[group_key] = ("unavailable", None)
                    return
                except HTTPException as exc:
                    probe_result_by_group[group_key] = ("timeout", None)
                    if group_has_unpinned and exc.status_code in (502, 503, 504):
                        transient_failures.append(
                            f"{representative.algorithm_name}@{representative.algorithm_version} ({exc.status_code})"
                        )
                        return
                    return
                except (TimeoutError, ConnectionError) as exc:
                    probe_result_by_group[group_key] = ("timeout", None)
                    if group_has_unpinned:
                        transient_failures.append(
                            f"{representative.algorithm_name}@{representative.algorithm_version} ({type(exc).__name__})"
                        )
                    return
        live_record = (
            copy.deepcopy(representative.code_identity) if representative.code_identity else None
        )
        live_sha = (live_record or {}).get("sha256")
        probe_result_by_group[group_key] = ("ok" if live_sha else "unavailable", live_sha)
        for node in nodes:
            if node.id in pinned:
                continue
            if live_record is not None and node is not representative:
                node.code_identity = {
                    **copy.deepcopy(live_record),
                    "effective_params": node.params,
                }

    await asyncio.gather(*(collect(key, nodes) for key, nodes in groups.items()))
    if transient_failures:
        sample = ", ".join(sorted(transient_failures)[:3])
        extra = f" 等 {len(transient_failures)} 项" if len(transient_failures) > 3 else ""
        raise ValueError(
            f"采集工作流其余节点的代码身份超时或连接中断（{sample}{extra}），为避免生成不完整或重复分裂的版本已中止提交，请稍后重试。"  # noqa: RUF001
        )

    # Separate deterministic version-level pinned metadata (stored in
    # case_versions and hashed into version_id, FREE of transient live_sha)
    # from admission-time live probe observations (stored on snapshot/attempt).
    pinned_version_nodes: dict[str, dict[str, Any]] = {}
    live_observations: dict[str, dict[str, Any]] = {}
    if pinned:
        for node in definition.nodes:
            if node.id not in pinned:
                continue
            entry = pinned[node.id]
            node.code_identity = copy.deepcopy(entry["code_identity"])
            group_key = (
                node.assigned_node_id,
                *package_key(node.algorithm_name, node.algorithm_version),
            )
            probe_status, live_sha = probe_result_by_group.get(group_key, ("unverified", None))
            pinned_sha = entry["pinned_code_sha256"]
            pinned_version_nodes[node.id] = {
                "algorithm_name": entry["algorithm_name"],
                "algorithm_version": entry["algorithm_version"],
                "pinned_code_sha256": pinned_sha,
            }
            if entry.get("scope") == "sibling":
                pinned_version_nodes[node.id]["scope"] = "sibling"
            if probe_status == "ok" and live_sha is not None:
                drifted = live_sha != pinned_sha
                live_observations[node.id] = {
                    "live_code_sha256": live_sha,
                    "code_drifted": drifted,
                    "live_code_status": "drifted" if drifted else "matched",
                }
            elif probe_status == "unavailable":
                live_observations[node.id] = {
                    "live_code_sha256": None,
                    "code_drifted": False,
                    "live_code_status": "unavailable",
                }
            else:
                live_observations[node.id] = {
                    "live_code_sha256": None,
                    "code_drifted": False,
                    "live_code_status": "unverified",
                }
    return pinned_version_nodes, live_observations


async def frozen_definition(
    app,
    workflow_id,
    draft,
    version_id,
    *,
    target=None,
    case_id=None,
    case_revision=None,
    required_nodes=None,
    case_values=None,
    inherit_unrun_identities_from_version_id=None,
    inherit_from_snapshot_id=None,
    preserve_unrun_sibling_identities: bool = False,
    allow_drop_pinned_identities: bool = False,
    reuse_pinned_head_if_unchanged: bool = False,
):
    if version_id is not None:
        cache = _version_cache(app)
        async with app.state.db.read() as conn:
            rows = await fetch(
                conn,
                "SELECT created_ts FROM case_versions WHERE workflow_id=? AND version_id=?",
                (workflow_id, version_id),
            )
            if rows:
                record = cache.get(version_id)
                if record is None:
                    raw_rows = await fetch(
                        conn,
                        "SELECT definition_json FROM case_versions WHERE workflow_id=? AND version_id=?",
                        (workflow_id, version_id),
                    )
                    if raw_rows:
                        parsed = await to_thread.run_sync(
                            WorkflowGraph.model_validate_json, raw_rows[0][0]
                        )
                        record = await to_thread.run_sync(
                            _cache_case_version, app, version_id, parsed
                        )
                if record is not None:
                    return VersionDefinition(
                        version_id, record.graph.model_copy(), rows[0][0], stored=True
                    )
        snapshot = await app.state.workflows.get_snapshot(version_id)
        if snapshot is None or snapshot.workflow_id != workflow_id or snapshot.case_id is not None:
            raise HTTPException(404, "Version not found")
        definition = draft_graph(snapshot.graph)
        # Restore requested parameters and keep the assignments used by the version.
        execution = snapshot.graph.execution or {}
        requested = execution.get("requested_nodes", {})
        for node in definition.nodes:
            original = requested.get(node.id, {}).get("params")
            if original is not None:
                node.params.update(
                    {
                        key: value
                        for key, value in original.items()
                        if key not in node.param_bindings
                    }
                )
        return VersionDefinition(version_id, definition, snapshot.created_ts, snapshot.graph)

    from hololab.gateway.device_bindings import DeviceBindingStore, resolve_devices
    from hololab.gateway.logical_arrays import plan_logical_arrays

    catalog = await async_catalog_for_graph(app.state.registry, draft.graph)

    def _compile_draft():
        compiled = draft_graph(draft.graph)
        plan_logical_arrays(
            compiled,
            catalog,
            required_nodes={target} if target is not None else required_nodes,
        )
        return compiled

    definition = await to_thread.run_sync(_compile_draft)
    definition.variable_values = {}
    binding_revision = None
    live_code_identities = None
    pinned_source_snapshot_id = None
    pinned_ancestor_job_ids = None
    pinned_live_observations = None
    if target is None:
        await resolve_devices(
            app,
            definition,
            workflow_id=workflow_id,
            required=required_nodes,
            prefer_idle=False,
        )
        await capture_code_identities(app, definition, required=required_nodes)
        if required_nodes is not None:
            await capture_optional_case_identities(app, definition, target=None)
        if not allow_drop_pinned_identities:
            await _guard_pinned_identity_drop(app, workflow_id, definition, target=None)
    else:
        selected = next((n for n in definition.nodes if n.id == target and is_task_node(n)), None)
        if selected is None:
            raise ValueError("This node is not runnable in the selected version")
        for node in definition.nodes:
            node.code_identity = None
        routing = await resolve_devices(
            app,
            definition,
            workflow_id=workflow_id,
            required={target},
            prefer_idle=False,
        )
        binding_revision = routing["revision"]
        bindings_map = routing.get("bindings")
        if bindings_map is None:
            bindings = await DeviceBindingStore(app.state.db).get(workflow_id)
            if binding_revision != bindings["revision"]:
                raise HTTPException(
                    409, "Device bindings changed during preparation; prepare again"
                )
            bindings_map = bindings["bindings"]
        await capture_code_identities(app, definition, required={target})
        if selected.kind == "algorithm" and not (selected.code_identity or {}).get("sha256"):
            raise ValueError(f"{target}: cannot verify the selected Pack code identity")
        if selected.kind == "algorithm" and selected.code_identity:
            live_code_identities = {
                (
                    selected.id,
                    selected.assigned_node_id,
                    selected.algorithm_name,
                    selected.algorithm_version,
                ): dict(selected.code_identity)
            }
        if inherit_unrun_identities_from_version_id is not None:
            (
                pinned_identities,
                pinned_source_snapshot_id,
                pinned_ancestor_job_ids,
            ) = await _resolve_pinned_upstream_identities(
                app,
                workflow_id,
                definition,
                target=target,
                case_id=case_id,
                case_revision=case_revision,
                case_values=case_values,
                base_version_id=inherit_unrun_identities_from_version_id,
                source_snapshot_id=inherit_from_snapshot_id,
                device_bindings=bindings_map,
            )
            if preserve_unrun_sibling_identities:
                pinned_siblings, pinned_sibling_job_ids = await _resolve_pinned_sibling_identities(
                    app,
                    workflow_id,
                    definition,
                    target=target,
                    case_values=case_values,
                    base_version_id=inherit_unrun_identities_from_version_id,
                    device_bindings=bindings_map,
                )
                if pinned_siblings:
                    pinned_identities = {**pinned_siblings, **pinned_identities}
                if pinned_sibling_job_ids:
                    pinned_ancestor_job_ids = sorted(
                        set(pinned_ancestor_job_ids) | set(pinned_sibling_job_ids)
                    )
            pinned_version_nodes, pinned_live_observations = await capture_optional_case_identities(
                app, definition, target, pinned_identities=pinned_identities
            )
            if pinned_version_nodes:
                execution = dict(definition.execution or {})
                execution["pinned_upstream_identities"] = {
                    "base_version_id": inherit_unrun_identities_from_version_id,
                    "nodes": pinned_version_nodes,
                }
                definition.execution = execution
        else:
            reused = await reuse_case_definition(
                app,
                workflow_id,
                draft.graph,
                definition,
                target,
                bindings_map,
                case_id,
                case_revision,
                active_values=case_values,
                reuse_pinned_head_if_unchanged=reuse_pinned_head_if_unchanged,
            )
            if reused is not None:
                return VersionDefinition(
                    reused.version_id,
                    reused.graph,
                    reused.created_ts,
                    binding_revision=binding_revision,
                    stored=True,
                    catalog=catalog,
                    live_code_identities=live_code_identities,
                )
            await capture_optional_case_identities(app, definition, target)
            if not allow_drop_pinned_identities:
                await _guard_pinned_identity_drop(app, workflow_id, definition, target=target)
    # Code identity contains effective parameters and may include diagnostic
    # metadata. Only the content hash belongs to the version identity.
    return VersionDefinition(
        compute_case_version_id(workflow_id, definition),
        definition,
        time.time(),
        binding_revision=binding_revision,
        catalog=catalog,
        live_code_identities=live_code_identities,
        pinned_base_version_id=inherit_unrun_identities_from_version_id,
        pinned_source_snapshot_id=pinned_source_snapshot_id,
        pinned_ancestor_job_ids=pinned_ancestor_job_ids,
        pinned_live_observations=pinned_live_observations,
    )


def _direct_claims(app) -> set[str]:
    claims = getattr(app.state, "case_direct_claims", None)
    if claims is None:
        claims = set()
        app.state.case_direct_claims = claims
    return claims


def _boot_window_waiting(app, definition, target=None) -> bool:
    return time.time() - app.state.gateway_started_ts < 8 and any(
        n.assigned_node_id and app.state.registry.get_session(n.assigned_node_id) is None
        for n in definition.nodes
        if is_task_node(n) and (target is None or n.id == target)
    )


def _can_direct_launch(app, definition, target) -> bool:
    tasks = getattr(app.state, "case_tasks", None)
    dispatcher = getattr(app.state, "case_dispatcher", None)
    if tasks is None or dispatcher is None or dispatcher.done():
        return False
    if len(tasks) + len(_direct_claims(app)) >= MAX_CONCURRENT_ATTEMPTS:
        return False
    return not _boot_window_waiting(app, definition, target)


def _spawn_case_task(
    app,
    workflow_id,
    attempt_id,
    case_id,
    definition,
    values,
    mode,
    target=None,
    *,
    preloaded_catalog=None,
    preverified_code_identities=None,
):
    running = app.state.case_tasks
    wake = app.state.case_wake

    def finished(task):
        running.discard(task)
        wake.set()
        if not task.cancelled() and (error := task.exception()):
            log.error("Case task could not record its result", error=str(error))

    task = asyncio.create_task(
        run_case(
            app,
            workflow_id,
            attempt_id,
            case_id,
            definition,
            values,
            mode,
            target,
            preloaded_catalog=preloaded_catalog,
            preverified_code_identities=preverified_code_identities,
        ),
        name=f"hololab-case-{attempt_id}",
    )
    running.add(task)
    task.add_done_callback(finished)
    return task


async def dispatch_cases(app):
    """Claim durable attempts as slots free up. Only queued rows can dispatch."""
    wake = app.state.case_wake
    running = app.state.case_tasks
    direct_claims = _direct_claims(app)
    cache = _version_cache(app)
    while True:
        wake.clear()
        capacity = MAX_CONCURRENT_ATTEMPTS - len(running) - len(direct_claims)
        if capacity > 0:
            async with app.state.db.read() as conn:
                queued = await fetch(
                    conn,
                    """
                    SELECT a.attempt_id,a.workflow_id,a.case_id,a.values_json,a.version_id,a.mode,a.target_node_id
                    FROM case_attempts a
                    WHERE a.state='queued' ORDER BY a.created_ts,a.attempt_id LIMIT ?
                    """,
                    (capacity,),
                )
                resolved_queued = []
                for aid, wid, cid, values, vid, mode, target in queued:
                    record = cache.get(vid)
                    if record is None:
                        raw_rows = await fetch(
                            conn,
                            "SELECT definition_json FROM case_versions WHERE version_id=?",
                            (vid,),
                        )
                        if not raw_rows:
                            continue
                        parsed = await to_thread.run_sync(
                            WorkflowGraph.model_validate_json, raw_rows[0][0]
                        )
                        record = await to_thread.run_sync(_cache_case_version, app, vid, parsed)
                    resolved_queued.append(
                        (aid, wid, cid, values, record.graph.model_copy(), mode, target)
                    )
            for aid, wid, cid, values, definition, mode, target in resolved_queued:
                # Node sessions reconnect after the gateway starts. Leave
                # persisted work queued during that initial registration window.
                if _boot_window_waiting(app, definition, target):
                    continue

                async def claim(conn, attempt_id=aid):
                    async with conn.execute(
                        "UPDATE case_attempts SET state='running' "
                        "WHERE attempt_id=? AND state='queued' RETURNING attempt_id",
                        (attempt_id,),
                    ) as cursor:
                        return await cursor.fetchone() is not None

                if await app.state.db.write(claim):
                    _spawn_case_task(
                        app, wid, aid, cid, definition, json.loads(values), mode, target
                    )
        # Poll as a fallback if the API client disconnected after admission
        # committed and before its request handler could signal this process.
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(wake.wait(), timeout=1.0)


async def run_case(
    app,
    workflow_id,
    attempt_id,
    case_id,
    definition,
    values,
    mode,
    target=None,
    *,
    preloaded_catalog=None,
    preverified_code_identities=None,
):
    from hololab.gateway.case_reuse import CaseReuse, incremental_parent
    from hololab.gateway.execution import run_snapshot
    from hololab.gateway.preparation import validate_prepared_graph

    async def status(state, error=None, snapshot_id=None):
        async def write(conn):
            await conn.execute(
                "UPDATE case_attempts SET state=?,error=? WHERE attempt_id=?",
                (state, error, attempt_id),
            )
            if error and snapshot_id:
                await conn.execute(
                    "INSERT OR REPLACE INTO snapshot_preparation_errors VALUES (?,?)",
                    (snapshot_id, error),
                )

        await app.state.db.write(write)

    sid = None
    created_new_snapshot = True
    try:
        if target is not None:
            from hololab.gateway.case_node_run import run_case_node

            async def published(snapshot_id, *, created_new=True):
                nonlocal sid, created_new_snapshot
                sid = snapshot_id
                created_new_snapshot = created_new

            await run_case_node(
                app,
                workflow_id,
                attempt_id,
                case_id,
                definition,
                values,
                target,
                published,
                preloaded_catalog=preloaded_catalog,
                preverified_code_identities=preverified_code_identities,
            )
            await status("done")
            return
        graph = definition.model_copy(deep=True)
        graph.variable_values = values
        prepared = await prepare_execution(app, graph)
        routing = resolve_graph_routing(prepared, use_frozen=True)
        if routing.decisions:
            from hololab.gateway.if_selection_cache import upsert_routing_if_selections

            async def _cache_if(conn):
                await upsert_routing_if_selections(
                    conn, workflow_id, case_id, prepared, routing, variable_values=values
                )

            await app.state.db.write(_cache_if)
        prepared_ids = set(prepared.execution["prepared_nodes"])
        for issue in prepared.execution["issues"]:
            nid = issue.get("node_id")
            if nid is not None and nid in routing.inactive_nodes:
                continue
            if nid not in prepared_ids:
                raise ValueError(issue["message"])
        validate_prepared_graph(app.state.registry, prepared)
        expected = {
            node.id: (node.code_identity or {}).get("sha256")
            for node in definition.nodes
            if node.kind == "algorithm"
        }
        for node in prepared.nodes:
            if node.id in routing.inactive_nodes:
                continue
            if node.kind == "algorithm" and (
                not expected.get(node.id)
                or (node.code_identity or {}).get("sha256") != expected[node.id]
            ):
                raise ValueError(f"{node.id}: cannot verify the selected version's code identity")
        parent = await incremental_parent(app, attempt_id) if mode == "incremental" else None
        snapshot = await app.state.workflows.create_snapshot(
            workflow_id=workflow_id,
            graph=prepared,
            case_attempt=(attempt_id, case_id),
            parent_snapshot_id=parent[0] if parent else None,
        )
        sid = snapshot.snapshot_id
        app.state.hub.case_snapshots[sid] = case_id
        async with app.state.db.read() as conn:
            ver_rows = await fetch(
                conn, "SELECT version_id FROM case_attempts WHERE attempt_id=?", (attempt_id,)
            )
        if ver_rows:
            from hololab.gateway.case_fork_sync import sync_sibling_cases_to_version

            await sync_sibling_cases_to_version(
                app,
                workflow_id=workflow_id,
                version_id=ver_rows[0][0],
                definition=definition,
                triggering_case_id=case_id,
                catalog=preloaded_catalog,
            )
        policy = await CaseReuse.for_attempt(app, snapshot, parent)
        await run_snapshot(
            app, snapshot_id=sid, graph=snapshot.graph, workflow_id=workflow_id, case_reuse=policy
        )
        await status("done")
    except Exception as exc:
        message = str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
        log.warning("Case execution failed", attempt_id=attempt_id, error=message)
        jobs = await app.state.jobs_store.list_by_snapshot(sid) if sid else []
        if target is not None:
            jobs = [job for job in jobs if job.get("graph_node_id") == target]
        error_sid = sid if created_new_snapshot else None
        if any(job["state"] in {"pending", "assigned", "running", "orphaned"} for job in jobs):
            await status("recovering", message, error_sid)
        else:
            state = "cancelled" if any(job["state"] == "cancelled" for job in jobs) else "failed"
            await status(state, message, error_sid)


@router.post("/batches", status_code=202)
async def run_batch(workflow_id: str, body: BatchRequest, request: Request):
    return await admit(
        workflow_id,
        request.app,
        body.batch_id,
        body.version_id,
        body.case_ids,
        body.mode,
        allow_drop_pinned_identities=body.allow_drop_pinned_identities,
    )


class RefreshIfSelectionRequest(BaseModel):
    condition: str | None = None
    condition_binding: str | None = None
    variables: dict[str, Any] | None = None
    variable_values: dict[str, Any] | None = None


@router.post("/{case_id}/nodes/{node_id}/refresh-selection")
async def refresh_if_selection(
    workflow_id: str,
    case_id: str,
    node_id: str,
    body: RefreshIfSelectionRequest,
    request: Request,
):
    """Lightweight single-IF evaluation updating the Case selection cache.

    Never creates a Job, Run, or Snapshot, and never waits on or schedules
    upstream nodes.
    """
    from hololab.constants import is_conditional
    from hololab.gateway.conditional import (
        IF_CONDITION_PARAM,
        evaluate_if_node,
        resolve_graph_variables,
    )
    from hololab.gateway.if_selection_cache import (
        compute_if_input_signature,
        resolve_if_condition_text,
        upsert_if_selection,
    )
    from hololab.gateway.workflows import GraphNode, VariableDeclaration

    app = request.app
    draft = await draft_for(app, workflow_id)
    async with app.state.db.read() as conn:
        all_cases = {
            row["case_id"]: row for row in await case_rows(conn, workflow_id, include_archived=True)
        }
    if case_id not in all_cases:
        raise HTTPException(404, "Case not found")
    if all_cases[case_id]["archived_ts"] is not None:
        raise HTTPException(409, "Archived Case cannot be refreshed; restore it first")
    cases = all_cases

    eval_graph = draft.graph.model_copy(deep=True)
    target = next((n for n in eval_graph.nodes if n.id == node_id), None)
    if target is None:
        if body.condition is None and body.condition_binding is None:
            raise HTTPException(404, f"Node {node_id!r} not found")
        target = GraphNode(
            id=node_id,
            kind="intrinsic",
            operation="if",
            algorithm_name="@builtin/if",
            algorithm_version="1",
            position={"x": 0.0, "y": 0.0},
            params={IF_CONDITION_PARAM: body.condition or ""},
        )
        eval_graph.nodes.append(target)
    elif not is_conditional(target):
        raise HTTPException(422, f"Node {node_id!r} is not an IF node")

    if body.variables is not None:
        eval_graph.variables = {
            k: VariableDeclaration.model_validate(v) for k, v in body.variables.items()
        }
    if body.condition is not None:
        target.params = {**(target.params or {}), IF_CONDITION_PARAM: body.condition}
    if body.condition_binding is not None:
        bindings = dict(target.param_bindings or {})
        if body.condition_binding:
            bindings[IF_CONDITION_PARAM] = body.condition_binding
        else:
            bindings.pop(IF_CONDITION_PARAM, None)
        target.param_bindings = bindings

    if body.variable_values is not None:
        cvals = dict(body.variable_values)
    else:
        overrides = cases[case_id]["values"]
        cvals = {}
        for name, declaration in eval_graph.variables.items():
            key = case_variable_key(name, declaration)
            if key in overrides:
                cvals[name] = overrides[key]

    resolved_vars, declared_vars = resolve_graph_variables(eval_graph, cvals)
    decision = evaluate_if_node(target, eval_graph, resolved_vars, declared_vars)
    cond_text, bound_var = resolve_if_condition_text(target, eval_graph, resolved_vars)
    sig = compute_if_input_signature(
        cond_text if cond_text is not None else decision.condition,
        decision.referenced_variables,
        resolved_vars,
        bound_var=bound_var,
    )

    async def _save(conn):
        return await upsert_if_selection(
            conn,
            workflow_id,
            case_id,
            node_id,
            decision=decision,
            input_signature=sig,
        )

    updated_ts = await app.state.db.write(_save)
    payload = decision.to_dict()
    payload["resolved_source"] = None
    return {
        "node_id": node_id,
        "case_id": case_id,
        "condition_expr": decision.condition,
        "input_signature": sig,
        "status": decision.status,
        "decision": payload,
        "updated_ts": updated_ts,
    }


@router.post("/versions/reanchor")
async def reanchor_version(
    workflow_id: str,
    body: CaseVersionReanchorRequest,
    request: Request,
):
    return await reanchor_case_version(workflow_id, body, request)


@router.post("/versions/{version_id}/rollback-reanchor")
async def rollback_reanchor(
    workflow_id: str,
    version_id: str,
    body: CaseVersionRollbackReanchorRequest,
    request: Request,
):
    return await rollback_reanchored_version(workflow_id, version_id, body, request)


@router.post("/{case_id}/nodes/{node_id}/run", status_code=202)
async def run_node(
    workflow_id: str, case_id: str, node_id: str, body: NodeRequest, request: Request
):
    from hololab.gateway.run_timing import case_timing_request

    return await admit(
        workflow_id,
        request.app,
        body.batch_id,
        body.version_id,
        [case_id],
        "full",
        target=node_id,
        expected_revision=str(body.case_revision),
        expected_draft_updated_ts=body.expected_draft_updated_ts,
        inherit_unrun_identities_from_version_id=body.inherit_unrun_identities_from_version_id,
        inherit_from_snapshot_id=body.inherit_from_snapshot_id,
        preserve_unrun_sibling_identities=body.preserve_unrun_sibling_identities,
        allow_drop_pinned_identities=body.allow_drop_pinned_identities,
        reuse_pinned_head_if_unchanged=body.reuse_pinned_head_if_unchanged,
        timing=case_timing_request(request.app, request, str(body.batch_id)),
    )


async def case_input_revision(conn, workflow_id, case_id, requested):
    # Old manual-run requests can carry the migration-time digest. Their
    # original request keys still govern retries of historical batches.
    if requested is None or requested.isdecimal():
        return requested
    match = await fetch(
        conn,
        "SELECT 1 FROM legacy_case_migration "
        "WHERE workflow_id=? AND case_id=? AND source_revision=?",
        (workflow_id, case_id, requested),
    )
    return "0" if match else requested


async def admit(
    workflow_id,
    app,
    batch_id,
    requested_version,
    selected_cases,
    mode,
    *,
    target=None,
    expected_revision=None,
    expected_draft_updated_ts=None,
    inherit_unrun_identities_from_version_id=None,
    inherit_from_snapshot_id=None,
    preserve_unrun_sibling_identities: bool = False,
    allow_drop_pinned_identities: bool = False,
    reuse_pinned_head_if_unchanged: bool = False,
    timing=None,
):
    pin_base_version = (
        inherit_unrun_identities_from_version_id.strip()
        if isinstance(inherit_unrun_identities_from_version_id, str)
        else inherit_unrun_identities_from_version_id
    )
    pin_source_snapshot = (
        inherit_from_snapshot_id.strip()
        if isinstance(inherit_from_snapshot_id, str)
        else inherit_from_snapshot_id
    )
    if inherit_unrun_identities_from_version_id is not None:
        if not pin_base_version:
            raise HTTPException(
                422, "inherit_unrun_identities_from_version_id must be a non-empty string"
            )
        if requested_version is not None:
            raise HTTPException(
                422,
                "Cannot specify both version_id and inherit_unrun_identities_from_version_id",
            )
        if target is None:
            raise HTTPException(
                422,
                "inherit_unrun_identities_from_version_id is only supported for single-node Case runs",
            )
    if inherit_from_snapshot_id is not None:
        if not pin_source_snapshot:
            raise HTTPException(422, "inherit_from_snapshot_id must be a non-empty string")
        if pin_base_version is None:
            raise HTTPException(
                422,
                "inherit_from_snapshot_id requires inherit_unrun_identities_from_version_id",
            )
    if preserve_unrun_sibling_identities and pin_base_version is None:
        raise HTTPException(
            422,
            "preserve_unrun_sibling_identities requires inherit_unrun_identities_from_version_id",
        )
    draft = await draft_for(app, workflow_id)
    wf_files = getattr(app.state.workflows, "workflow_files", None)
    draft_file_token = (
        wf_files.cached_file_token(workflow_id, draft.updated_ts) if wf_files is not None else None
    )
    batch = str(batch_id)
    case_ids = sorted(set(selected_cases))
    manual_request_key = [
        requested_version,
        case_ids,
        "manual",
        target,
        expected_revision,
        expected_draft_updated_ts,
    ]
    if pin_base_version is not None:
        manual_request_key.extend(["inherit-unrun", pin_base_version, pin_source_snapshot])
        if preserve_unrun_sibling_identities:
            manual_request_key.append("preserve-siblings")
    elif allow_drop_pinned_identities:
        manual_request_key.append("allow-drop-pinned")
    if reuse_pinned_head_if_unchanged:
        manual_request_key.append("reuse-pinned-head")
    batch_request_key = (
        [requested_version, case_ids] if mode == "full" else [requested_version, case_ids, mode]
    )
    if allow_drop_pinned_identities:
        batch_request_key.append("allow-drop-pinned")
    request_key = json.dumps(manual_request_key if target is not None else batch_request_key)

    new_attempts = []

    async def existing(conn):
        rows = await fetch(
            conn,
            "SELECT request_json,attempts_json FROM case_batches WHERE workflow_id=? AND batch_id=?",
            (workflow_id, batch),
        )
        if rows:
            if rows[0][0] != request_key:
                raise HTTPException(409, "Batch ID already used for a different selection")
            return json.loads(rows[0][1])
        return None

    async with app.state.db.read() as conn:
        prior = await existing(conn)
        revision_guard = await case_input_revision(
            conn, workflow_id, case_ids[0], expected_revision
        )
    if prior is not None:
        return {"batch_id": batch, "attempts": prior}

    if (
        requested_version is None
        and expected_draft_updated_ts is not None
        and draft.updated_ts != expected_draft_updated_ts
    ):
        raise HTTPException(409, "Workflow draft changed. Refresh before running this node.")
    await reconcile(app, workflow_id)
    async with app.state.db.read() as conn:
        pre_all = {
            row["case_id"]: row for row in await case_rows(conn, workflow_id, include_archived=True)
        }
    if not set(case_ids) <= pre_all.keys():
        raise HTTPException(404, "Case not found")
    if any(pre_all[cid]["archived_ts"] is not None for cid in case_ids):
        raise HTTPException(409, "Archived Case cannot be run; restore it first")
    if (
        pin_base_version is not None
        and revision_guard is not None
        and str(pre_all[case_ids[0]]["revision"]) != revision_guard
    ):
        raise HTTPException(409, "Case values changed. Reload the Case before running this node.")
    pre_required_nodes: set[str] | None = None
    single_case_values: dict | None = None
    has_if = any(n.kind == "intrinsic" and n.operation == "if" for n in draft.graph.nodes)
    if requested_version is None and (
        has_if or (target is not None and pin_base_version is not None)
    ):
        pre_cases = pre_all
        union_active: set[str] = set()
        for cid in case_ids:
            overrides = pre_cases[cid]["values"]
            cvals = {}
            for name, declaration in draft.graph.variables.items():
                key = case_variable_key(name, declaration)
                if key in overrides:
                    cvals[name] = overrides[key]
            if target is not None and cid == case_ids[0]:
                single_case_values = cvals
            if has_if:
                c_routing = resolve_graph_routing(draft.graph, variable_values=cvals)
                union_active.update(c_routing.active_nodes)
        if target is None and has_if:
            pre_required_nodes = union_active
    try:
        version = await frozen_definition(
            app,
            workflow_id,
            draft,
            requested_version,
            target=target,
            case_id=case_ids[0] if target is not None else None,
            case_revision=revision_guard,
            required_nodes=pre_required_nodes,
            case_values=single_case_values,
            inherit_unrun_identities_from_version_id=pin_base_version,
            inherit_from_snapshot_id=pin_source_snapshot,
            preserve_unrun_sibling_identities=preserve_unrun_sibling_identities,
            allow_drop_pinned_identities=allow_drop_pinned_identities,
            reuse_pinned_head_if_unchanged=reuse_pinned_head_if_unchanged,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not any(is_task_node(n) for n in version.graph.nodes):
        raise HTTPException(422, "This version has no runnable nodes")
    if target is not None and not any(
        n.id == target and is_task_node(n) for n in version.graph.nodes
    ):
        raise HTTPException(422, "This node is not runnable in the selected version")
    if requested_version is None and (
        draft_file_token is None
        or not await wf_files.matches_file_token(workflow_id, draft.updated_ts, draft_file_token)
    ):
        current = await draft_for(app, workflow_id)
        if current.updated_ts != draft.updated_ts or (
            current.graph != draft.graph
            and await to_thread.run_sync(case_recipe_key, current.graph)
            != await to_thread.run_sync(case_recipe_key, draft.graph)
        ):
            raise HTTPException(409, "Workflow draft changed. Refresh before running this node.")
    version.graph.variable_values = {}
    version_id = version.version_id
    if not version.stored and version_id not in _version_cache(app):
        async with app.state.db.read() as conn:
            raw_existing = await fetch(
                conn, "SELECT definition_json FROM case_versions WHERE version_id=?", (version_id,)
            )
        if raw_existing:
            parsed = await to_thread.run_sync(WorkflowGraph.model_validate_json, raw_existing[0][0])
            await to_thread.run_sync(_cache_case_version, app, version_id, parsed)
    direct_claims = _direct_claims(app)
    direct_launches: list[tuple[str, str, WorkflowGraph, dict]] = []

    async def write(conn):
        prior = await existing(conn)
        if prior is not None:
            return prior
        if requested_version is None:
            current_ts = await app.state.workflows._read_updated_ts(conn, workflow_id)
            if current_ts != draft.updated_ts:
                raise HTTPException(
                    409, "Workflow draft changed. Refresh before running this node."
                )
        if version.binding_revision is not None:
            from hololab.gateway.device_bindings import DeviceBindingStore

            binding = await DeviceBindingStore._read(conn, workflow_id)
            if binding["revision"] != version.binding_revision:
                raise HTTPException(
                    409, "Device bindings changed during preparation; prepare again"
                )
        all_cases = {
            row["case_id"]: row for row in await case_rows(conn, workflow_id, include_archived=True)
        }
        if not set(case_ids) <= all_cases.keys():
            raise HTTPException(404, "Case not found")
        if any(all_cases[cid]["archived_ts"] is not None for cid in case_ids):
            raise HTTPException(409, "Archived Case cannot be run; restore it first")
        cases = all_cases
        if pin_base_version is not None:
            from hololab.gateway.artifact_lifecycle import (
                validate_input_references,
                validate_job_references,
            )
            from hololab.gateway.case_fork_sync import find_latest_case_parent

            cid0 = case_ids[0]
            rev0 = str(cases[cid0]["revision"])
            if revision_guard is not None and rev0 != revision_guard:
                raise HTTPException(
                    409, "Case values changed. Reload the Case before running this node."
                )
            active_any = await fetch(
                conn,
                "SELECT attempt_id, version_id FROM case_attempts WHERE workflow_id=? AND case_id=? "
                "AND state IN ('queued','running','recovering') LIMIT 1",
                (workflow_id, cid0),
            )
            if active_any:
                raise HTTPException(
                    409,
                    f"Case {cid0!r} already has an active run (version {active_any[0][1]})",
                )
            tx_latest = await find_latest_case_parent(
                conn,
                workflow_id=workflow_id,
                case_id=cid0,
                version_id="__new_pinned_version__",
                revision=rev0,
            )
            if (
                tx_latest is None
                or tx_latest.version_id != pin_base_version
                or tx_latest.snapshot_id != version.pinned_source_snapshot_id
            ):
                raise HTTPException(
                    409,
                    f"Case {cid0!r} latest published snapshot changed concurrently; "
                    f"expected {version.pinned_source_snapshot_id} on {pin_base_version}",
                )
            # Guard against an older snapshot on the target version_id hijacking
            # run_case_node's same-version parent lookup ahead of the requested
            # cross-version base snapshot.
            tx_effective = await find_latest_case_parent(
                conn,
                workflow_id=workflow_id,
                case_id=cid0,
                version_id=version_id,
                revision=rev0,
            )
            if (
                tx_effective is None
                or tx_effective.snapshot_id != version.pinned_source_snapshot_id
            ):
                raise HTTPException(
                    409,
                    f"Case {cid0!r} already has a snapshot ({tx_effective.snapshot_id if tx_effective else None}) "
                    f"on target version {version_id} that supersedes requested source snapshot "
                    f"{version.pinned_source_snapshot_id}",
                )
            snap_alive = await fetch(
                conn,
                "SELECT 1 FROM snapshots WHERE snapshot_id=? AND workflow_id=? AND case_id=?",
                (version.pinned_source_snapshot_id, workflow_id, cid0),
            )
            if not snap_alive:
                raise HTTPException(
                    409,
                    f"Source snapshot {version.pinned_source_snapshot_id} was removed concurrently",
                )
            if version.pinned_ancestor_job_ids:
                await validate_job_references(conn, version.pinned_ancestor_job_ids)
                placeholders = ",".join("?" for _ in version.pinned_ancestor_job_ids)
                live_handles = await fetch(
                    conn,
                    f"SELECT job_id, handle_id FROM handles WHERE job_id IN ({placeholders}) "
                    "AND output_port_name IS NOT NULL AND deleted_ts IS NULL",
                    tuple(version.pinned_ancestor_job_ids),
                )
                jobs_with_handles = {r[0] for r in live_handles}
                missing_jobs = set(version.pinned_ancestor_job_ids) - jobs_with_handles
                if missing_jobs:
                    raise HTTPException(
                        409,
                        "Pinned backing job output handle was deleted concurrently",
                    )
                if live_handles:
                    await validate_input_references(conn, [r[1] for r in live_handles])
        cached_version = _version_cache(app).get(version_id)
        if version.stored or cached_version is not None:
            stored = await fetch(
                conn, "SELECT 1 FROM case_versions WHERE version_id=?", (version_id,)
            )
            if stored:
                frozen = cached_version.graph if cached_version is not None else version.graph
            else:
                stored = []
        else:
            stored = await fetch(
                conn, "SELECT definition_json FROM case_versions WHERE version_id=?", (version_id,)
            )
            if stored:
                frozen = _cache_case_version(
                    app, version_id, WorkflowGraph.model_validate_json(stored[0][0])
                ).graph
        if not stored:
            if version.stored:
                raise HTTPException(
                    409, "Case version was removed during admission. Reload the Case."
                )
            if version.source_graph is not None:
                rows = await fetch(
                    conn,
                    "SELECT graph_json FROM snapshots WHERE snapshot_id=? AND case_id IS NULL",
                    (version_id,),
                )
                if (
                    not rows
                    or WorkflowGraph.model_validate_json(rows[0][0]) != version.source_graph
                ):
                    raise HTTPException(
                        409, "Version changed during admission. Select the snapshot again."
                    )
            frozen = version.graph
            await conn.execute(
                "INSERT INTO case_versions (version_id,workflow_id,definition_json,created_ts)"
                " VALUES (?,?,?,?)",
                (
                    version_id,
                    workflow_id,
                    frozen.model_dump_json(exclude_none=True),
                    version.created_ts,
                ),
            )
            _cache_case_version(app, version_id, frozen)
        attempts = []
        try:
            for cid in case_ids:
                case = cases[cid]
                revision = str(case["revision"])
                if revision_guard is not None and revision != revision_guard:
                    raise HTTPException(
                        409, "Case values changed. Reload the Case before running this node."
                    )
                active = await fetch(
                    conn,
                    "SELECT attempt_id,mode,case_revision,target_node_id FROM case_attempts WHERE version_id=? AND case_id=? "
                    "AND state IN ('queued','running','recovering')",
                    (version_id, cid),
                )
                if active and (active[0][1] != mode or active[0][3] != target):
                    raise HTTPException(
                        409, "Another run is already active for this version and Case"
                    )
                if active and active[0][2] != revision:
                    raise HTTPException(
                        409, "An earlier revision of this Case is already running this version"
                    )
                aid = active[0][0] if active else str(uuid.uuid4())
                attempt_entry: dict[str, Any] = {
                    "case_id": cid,
                    "attempt_id": aid,
                    "version_id": version_id,
                }
                if pin_base_version is not None:
                    attempt_entry["pinned_base_version_id"] = pin_base_version
                    attempt_entry["pinned_source_snapshot_id"] = version.pinned_source_snapshot_id
                    if version.pinned_live_observations:
                        attempt_entry["pinned_live_observations"] = version.pinned_live_observations
                attempts.append(attempt_entry)
                if active:
                    continue
                new_attempts.append(aid)
                overrides = case["values"]
                values = {}
                for name, declaration in frozen.variables.items():
                    key = case_variable_key(name, declaration)
                    if key in overrides:
                        values[name] = overrides[key]
                direct = (
                    target is not None
                    and len(case_ids) == 1
                    and _can_direct_launch(app, frozen, target)
                )
                initial_state = "running" if direct else "queued"
                if direct:
                    direct_claims.add(aid)
                    direct_launches.append((aid, cid, frozen.model_copy(), values))
                await conn.execute(
                    "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,batch_id,"
                    "case_revision,values_json,state,created_ts,mode,target_node_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        aid,
                        workflow_id,
                        cid,
                        version_id,
                        batch,
                        revision,
                        json.dumps(values),
                        initial_state,
                        time.time(),
                        mode,
                        target,
                    ),
                )
            await conn.execute(
                "INSERT INTO case_batches VALUES (?,?,?,?)",
                (workflow_id, batch, request_key, json.dumps(attempts)),
            )
        except BaseException:
            for launched_aid, *_ in direct_launches:
                direct_claims.discard(launched_aid)
            direct_launches.clear()
            raise
        return attempts

    async def _commit_admit():
        try:
            committed = await app.state.db.write(write)
        except BaseException:
            for launched_aid, *_ in direct_launches:
                direct_claims.discard(launched_aid)
            direct_launches.clear()
            raise
        if timing and new_attempts:
            from hololab.gateway.run_timing import remember_case_timing

            remember_case_timing(app, new_attempts[0], timing)
        if direct_launches:
            for launched_aid, launched_cid, launched_def, launched_values in direct_launches:
                try:
                    _spawn_case_task(
                        app,
                        workflow_id,
                        launched_aid,
                        launched_cid,
                        launched_def,
                        launched_values,
                        mode,
                        target,
                        preloaded_catalog=version.catalog,
                        preverified_code_identities=version.live_code_identities,
                    )
                finally:
                    direct_claims.discard(launched_aid)
        else:
            app.state.case_wake.set()
        return committed

    commit_task = asyncio.create_task(_commit_admit())
    try:
        attempts = await asyncio.shield(commit_task)
    except asyncio.CancelledError:
        commit_task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        raise
    return {"batch_id": batch, "attempts": attempts}
