"""Case revisions and execution attempts over immutable workflow definitions."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, StrictStr

from hololab.gateway.preparation import (
    capture_code_identities,
    digest,
    prepare_execution,
)
from hololab.gateway.workflows import WorkflowGraph, draft_graph, is_task_node
from hololab.logging import get_logger

router = APIRouter(prefix="/api/workflows/{workflow_id}/cases", tags=["cases"])
log = get_logger("gateway.cases")
DEFAULT_CASE = "default"
MAX_CONCURRENT_ATTEMPTS = 2


class CaseName(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class NewCase(CaseName):
    copy_from: str = DEFAULT_CASE


class CaseValues(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    revision: int = Field(ge=0)
    values: dict[str, StrictStr | StrictInt | StrictFloat | None]


class BatchRequest(BaseModel):
    mode: Literal["full", "incremental"] = "full"
    batch_id: uuid.UUID
    version_id: str | None = None
    case_ids: list[str] = Field(min_length=1, max_length=50)


class NodeRequest(BaseModel):
    batch_id: uuid.UUID
    version_id: str | None = None
    case_revision: StrictInt | StrictStr
    expected_draft_updated_ts: float | None = None


async def fetch(conn, sql, args=()):
    async with conn.execute(sql, args) as cur:
        return await cur.fetchall()


async def draft_for(app, workflow_id):
    row = await app.state.workflows.get_draft(workflow_id)
    if row is None:
        raise HTTPException(404, "Workflow not found")
    return row


def case_variable_key(name, declaration):
    key = (declaration.model_extra or {}).get("case_value_key")
    return key if isinstance(key, str) and key else name


def default_values_by_key(graph):
    return {
        case_variable_key(name, graph.variables[name]) if name in graph.variables else name: value
        for name, value in graph.variable_values.items()
    }


async def case_rows(conn, workflow_id, draft):
    rows = await fetch(
        conn,
        "SELECT case_id,name,values_json,revision FROM workflow_cases "
        "WHERE workflow_id=? ORDER BY created_ts,case_id",
        (workflow_id,),
    )
    default_label = await fetch(
        conn, "SELECT name FROM workflow_default_case_names WHERE workflow_id=?", (workflow_id,)
    )
    return [
        {
            "case_id": DEFAULT_CASE,
            "name": default_label[0][0] if default_label else "Default",
            "values": draft.graph.variable_values,
            "revision": digest(draft.graph.variable_values),
        },
        *(
            {"case_id": cid, "name": name, "values": json.loads(values), "revision": rev}
            for cid, name, values, rev in rows
        ),
    ]


def checked_case_name(raw, case_id=None):
    name = raw.strip()
    if not name or (name.casefold() == "default" and case_id != DEFAULT_CASE):
        raise HTTPException(422, "Use a non-empty, unique Case name")
    return name


def require_unique_name(rows, name, case_id=None):
    if any(row["case_id"] != case_id and row["name"].casefold() == name.casefold() for row in rows):
        raise HTTPException(409, "Case name already exists")


@router.post("")
async def create_case(workflow_id: str, body: NewCase, request: Request):
    app = request.app
    draft = await draft_for(app, workflow_id)
    name = checked_case_name(body.name)

    async def write(conn):
        rows = await case_rows(conn, workflow_id, draft)
        require_unique_name(rows, name)
        source = next((row for row in rows if row["case_id"] == body.copy_from), None)
        if source is None:
            raise HTTPException(404, "Source Case not found")
        cid = str(uuid.uuid4())
        values = (
            default_values_by_key(draft.graph)
            if body.copy_from == DEFAULT_CASE
            else source["values"]
        )
        await conn.execute(
            "INSERT INTO workflow_cases VALUES (?,?,?,?,0,?)",
            (cid, workflow_id, name, json.dumps(values), time.time()),
        )
        return {"case_id": cid, "name": name, "values": values, "revision": 0}

    return await app.state.db.write(write)


@router.patch("/{case_id}/name")
async def rename_case(workflow_id: str, case_id: str, body: CaseName, request: Request):
    app = request.app
    draft = await draft_for(app, workflow_id)
    name = checked_case_name(body.name, case_id)

    async def write(conn):
        rows = await case_rows(conn, workflow_id, draft)
        if not any(row["case_id"] == case_id for row in rows):
            raise HTTPException(404, "Case not found")
        require_unique_name(rows, name, case_id)
        if case_id == DEFAULT_CASE:
            await conn.execute(
                "INSERT INTO workflow_default_case_names(workflow_id,name) VALUES (?,?) "
                "ON CONFLICT(workflow_id) DO UPDATE SET name=excluded.name",
                (workflow_id, name),
            )
        else:
            await conn.execute(
                "UPDATE workflow_cases SET name=? WHERE workflow_id=? AND case_id=?",
                (name, workflow_id, case_id),
            )
        return {"case_id": case_id, "name": name}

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
        expected = {"path": (str,), "int": (int,), "float": (int, float)}[declaration.type]
        if value is not None and type(value) not in expected:
            raise HTTPException(422, f"Invalid value type for variable {key!r}")

    async def write(conn):
        async with conn.execute(
            "UPDATE workflow_cases SET values_json=?, revision=revision+1 "
            "WHERE workflow_id=? AND case_id=? AND revision=? RETURNING revision",
            (json.dumps(body.values, allow_nan=False), workflow_id, case_id, body.revision),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            existing = await fetch(
                conn,
                "SELECT 1 FROM workflow_cases WHERE workflow_id=? AND case_id=?",
                (workflow_id, case_id),
            )
            if not existing:
                raise HTTPException(404, "Case not found")
            raise HTTPException(
                409,
                "Case values changed in another session. Reload the saved values before editing again.",
            )
        return {"case_id": case_id, "values": body.values, "revision": row[0]}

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
            complete = sid and done == sum(
                is_task_node(node) for node in WorkflowGraph.model_validate_json(graph_json).nodes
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
    app.state.case_wake = asyncio.Event()
    app.state.hub.case_snapshots.update(await app.state.db.write(write))
    await reconcile(app)
    app.state.case_dispatcher = asyncio.create_task(
        dispatch_cases(app), name="hololab-case-dispatcher"
    )


async def stop_cases(app):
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
        provenance = "inherited" if state == "done" and not executed else "mixed"
    else:
        provenance = "executed" if executed else None
    return {"executed_nodes": executed, "inherited_nodes": inherited, "provenance": provenance}


@router.get("")
async def get_cases(workflow_id: str, request: Request, all_versions: bool = False):
    app = request.app
    draft = await draft_for(app, workflow_id)
    await reconcile(app, workflow_id)
    async with app.state.db.read() as conn:
        cases = await case_rows(conn, workflow_id, draft)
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
            SELECT attempt_id,case_id,version_id,batch_id,case_revision,snapshot_id,state,error,
                   created_ts,mode,target_node_id,snapshot_published, {ATTEMPT_COUNTS}
            FROM case_attempts a WHERE workflow_id=?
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
                "snapshot_id": sid,
                "state": state,
                "error": error,
                "created_ts": ts,
                "mode": mode if target is None else "manual",
                "target_node_id": target,
                "snapshot_published": bool(published or sid),
                **attempt_provenance(total, inherited, state),
            }
            for aid, cid, vid, batch, rev, sid, state, error, ts, mode, target, published, total, inherited in attempts
        ],
    }


class CasePreviewOutput(BaseModel):
    job_id: str
    source_snapshot_id: str | None
    arrayed: bool
    outputs: dict[str, str]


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
            SELECT s.case_id,a.version_id
            FROM snapshots s LEFT JOIN case_attempts a
              ON a.snapshot_id=s.snapshot_id AND a.workflow_id=s.workflow_id
              AND a.case_id=s.case_id
            WHERE s.snapshot_id=? AND s.workflow_id=?
            """,
            (snapshot_id, workflow_id),
        )
        if not snapshots or tuple(snapshots[0]) != (case_id, version_id):
            raise HTTPException(404, "Snapshot does not belong to this Case and version")
        for role, node in (("input", input_node), ("output", output_node)):
            if not node:
                continue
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
                (snapshot_id, node),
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
            results[role] = CasePreviewOutput(
                job_id=job_id,
                source_snapshot_id=source_id if source_id != snapshot_id else None,
                arrayed=shards is not None,
                outputs={port: handle for port, handle, deleted in handles if deleted is None},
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
                f"""SELECT state,error,snapshot_id,case_revision,values_json,mode,target_node_id, {ATTEMPT_COUNTS}
                    FROM case_attempts a WHERE attempt_id=?""",
                (entry["attempt_id"],),
            )
            state, error, sid, revision, values, mode, target, total, inherited = attempts[0]
            entry.update(
                state=state,
                error=error,
                snapshot_id=sid,
                case_revision=revision,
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


def case_recipe_key(graph):
    identity = graph.model_dump(
        mode="json",
        exclude={
            "variable_values",
            "case_preview_nodes",
        },
    )
    for node in identity["nodes"]:
        for field in ("position", "preview_open", "comment", "code_identity", "assigned_node_id"):
            node.pop(field, None)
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
):
    """Reuse a frozen recipe only when the selected executable still matches."""
    wanted = next(node for node in definition.nodes if node.id == target)
    required = {target}
    while (
        expanded := {edge.source for edge in definition.edges if edge.target in required} - required
    ):
        required.update(expanded)
    explicit = {
        node.id: bindings.get(node.device) or node.assigned_node_id
        for node in authored.nodes
        if node.id in required
    }
    explicit[target] = wanted.assigned_node_id
    key = case_recipe_key(definition)
    async with app.state.db.read() as conn:
        rows = await fetch(
            conn,
            """
            SELECT v.version_id,v.definition_json,v.created_ts FROM case_versions v
            WHERE v.workflow_id=?
            ORDER BY EXISTS (
                SELECT 1 FROM case_attempts a WHERE a.workflow_id=v.workflow_id
                  AND a.version_id=v.version_id AND a.case_id=? AND a.case_revision=?
                  AND a.snapshot_id IS NOT NULL
            ) DESC, v.created_ts DESC LIMIT 16
        """,
            (workflow_id, case_id, case_revision),
        )
    for version_id, raw, created_ts in rows:
        frozen = WorkflowGraph.model_validate_json(raw)
        if case_recipe_key(frozen) != key:
            continue
        records = {node.id: node for node in frozen.nodes}
        if any(
            node_id not in records or records[node_id].assigned_node_id != worker
            for node_id, worker in explicit.items()
            if worker is not None
        ):
            continue
        if wanted.kind == "algorithm" and (
            (records[target].code_identity or {}).get("sha256")
            != (wanted.code_identity or {}).get("sha256")
        ):
            continue
        return VersionDefinition(version_id, frozen, created_ts)
    return None


async def capture_optional_case_identities(app, definition, target):
    # Keep an immutable code record for other runnable slots where possible,
    # so a fresh normal Case version can still be used across its nodes.
    from collections import defaultdict

    from hololab.package_identity import package_key

    groups = defaultdict(list)
    for node in definition.nodes:
        if node.kind == "algorithm" and node.assigned_node_id:
            groups[
                (node.assigned_node_id, *package_key(node.algorithm_name, node.algorithm_version))
            ].append(node)
    semaphore = asyncio.Semaphore(6)

    async def collect(nodes):
        representative = next((node for node in nodes if node.id == target), nodes[0])
        if representative.id != target:
            async with semaphore:
                try:
                    await capture_code_identities(app, definition, required={representative.id})
                except (ValueError, HTTPException, ConnectionError, TimeoutError):
                    return
        if representative.code_identity:
            for node in nodes:
                if node is not representative:
                    node.code_identity = {
                        **representative.code_identity,
                        "effective_params": node.params,
                    }

    # Optional providers may be offline or busy. They cannot hold admission
    # indefinitely, and missing evidence never authorizes later execution.
    with suppress(TimeoutError):
        async with asyncio.timeout(3):
            await asyncio.gather(*(collect(nodes) for nodes in groups.values()))


async def frozen_definition(
    app, workflow_id, draft, version_id, *, target=None, case_id=None, case_revision=None
):
    if version_id is not None:
        async with app.state.db.read() as conn:
            rows = await fetch(
                conn,
                "SELECT definition_json,created_ts FROM case_versions WHERE workflow_id=? AND version_id=?",
                (workflow_id, version_id),
            )
        if rows:
            return VersionDefinition(
                version_id, WorkflowGraph.model_validate_json(rows[0][0]), rows[0][1], stored=True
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
    from hololab.gateway.logical_arrays import compile_logical_arrays

    definition = compile_logical_arrays(draft_graph(draft.graph), app.state.registry.catalog_json())
    definition.variable_values = {}
    binding_revision = None
    if target is None:
        await resolve_devices(app, definition, workflow_id=workflow_id, prefer_idle=False)
        await capture_code_identities(app, definition)
    else:
        selected = next((n for n in definition.nodes if n.id == target and is_task_node(n)), None)
        if selected is None:
            raise ValueError("This node is not runnable in the selected version")
        for node in definition.nodes:
            node.code_identity = None
        bindings = await DeviceBindingStore(app.state.db).get(workflow_id)
        routing = await resolve_devices(
            app,
            definition,
            workflow_id=workflow_id,
            required={target},
            prefer_idle=False,
        )
        binding_revision = routing["revision"]
        if binding_revision != bindings["revision"]:
            raise HTTPException(409, "Device bindings changed during preparation; prepare again")
        await capture_code_identities(app, definition, required={target})
        if selected.kind == "algorithm" and not (selected.code_identity or {}).get("sha256"):
            raise ValueError(f"{target}: cannot verify the selected Pack code identity")
        reused = await reuse_case_definition(
            app,
            workflow_id,
            draft.graph,
            definition,
            target,
            bindings["bindings"],
            case_id,
            case_revision,
        )
        if reused is not None:
            return VersionDefinition(
                reused.version_id,
                reused.graph,
                reused.created_ts,
                binding_revision=binding_revision,
                stored=True,
            )
        await capture_optional_case_identities(app, definition, target)
    # Code identity contains effective parameters and may include diagnostic
    # metadata. Only the content hash belongs to the version identity.
    identity = definition.model_dump(mode="json", exclude={"variable_values", "case_preview_nodes"})
    for node in identity["nodes"]:
        node["code_identity"] = (node.get("code_identity") or {}).get("sha256")
        node.pop("position", None)
        node.pop("preview_open", None)
    return VersionDefinition(
        digest([workflow_id, identity]), definition, time.time(), binding_revision=binding_revision
    )


async def dispatch_cases(app):
    """Claim durable attempts as slots free up. Only queued rows can dispatch."""
    wake = app.state.case_wake
    running = app.state.case_tasks

    def finished(task):
        running.discard(task)
        wake.set()
        if not task.cancelled() and (error := task.exception()):
            log.error("Case task could not record its result", error=str(error))

    while True:
        wake.clear()
        capacity = MAX_CONCURRENT_ATTEMPTS - len(running)
        if capacity > 0:
            async with app.state.db.read() as conn:
                queued = await fetch(
                    conn,
                    """
                    SELECT a.attempt_id,a.workflow_id,a.case_id,a.values_json,v.definition_json,a.mode,a.target_node_id
                    FROM case_attempts a JOIN case_versions v USING (version_id)
                    WHERE a.state='queued' ORDER BY a.created_ts,a.attempt_id LIMIT ?
                    """,
                    (capacity,),
                )
            for aid, wid, cid, values, graph, mode, target in queued:
                definition = WorkflowGraph.model_validate_json(graph)
                # Node sessions reconnect after the gateway starts. Leave
                # persisted work queued during that initial registration window.
                if time.time() - app.state.gateway_started_ts < 8 and any(
                    n.assigned_node_id
                    and app.state.registry.get_session(n.assigned_node_id) is None
                    for n in definition.nodes
                    if is_task_node(n) and (target is None or n.id == target)
                ):
                    continue

                async def claim(conn, attempt_id=aid):
                    async with conn.execute(
                        "UPDATE case_attempts SET state='running' "
                        "WHERE attempt_id=? AND state='queued' RETURNING attempt_id",
                        (attempt_id,),
                    ) as cursor:
                        return await cursor.fetchone() is not None

                if await app.state.db.write(claim):
                    task = asyncio.create_task(
                        run_case(
                            app,
                            wid,
                            aid,
                            cid,
                            definition,
                            json.loads(values),
                            mode,
                            target,
                        ),
                        name=f"hololab-case-{aid}",
                    )
                    running.add(task)
                    task.add_done_callback(finished)
        # Poll as a fallback if the API client disconnected after admission
        # committed and before its request handler could signal this process.
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(wake.wait(), timeout=1.0)


async def run_case(app, workflow_id, attempt_id, case_id, definition, values, mode, target=None):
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
    try:
        if target is not None:
            from hololab.gateway.case_node_run import run_case_node

            async def published(snapshot_id):
                nonlocal sid
                sid = snapshot_id

            await run_case_node(
                app, workflow_id, attempt_id, case_id, definition, values, target, published
            )
            await status("done")
            return
        graph = definition.model_copy(deep=True)
        graph.variable_values = values
        prepared = await prepare_execution(app, graph)
        prepared_ids = set(prepared.execution["prepared_nodes"])
        for issue in prepared.execution["issues"]:
            if issue.get("node_id") not in prepared_ids:
                raise ValueError(issue["message"])
        validate_prepared_graph(app.state.registry, prepared)
        expected = {
            node.id: (node.code_identity or {}).get("sha256")
            for node in definition.nodes
            if node.kind == "algorithm"
        }
        for node in prepared.nodes:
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
        policy = await CaseReuse.for_attempt(app, snapshot, parent)
        await run_snapshot(
            app, snapshot_id=sid, graph=snapshot.graph, workflow_id=workflow_id, case_reuse=policy
        )
        await status("done")
    except Exception as exc:
        message = str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
        log.warning("Case execution failed", attempt_id=attempt_id, error=message)
        jobs = await app.state.jobs_store.list_by_snapshot(sid) if sid else []
        if any(job["state"] in {"pending", "assigned", "running", "orphaned"} for job in jobs):
            await status("recovering", message, sid)
        else:
            state = "cancelled" if any(job["state"] == "cancelled" for job in jobs) else "failed"
            await status(state, message, sid)


@router.post("/batches", status_code=202)
async def run_batch(workflow_id: str, body: BatchRequest, request: Request):
    return await admit(
        workflow_id, request.app, body.batch_id, body.version_id, body.case_ids, body.mode
    )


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
        timing=case_timing_request(request.app, request, str(body.batch_id)),
    )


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
    timing=None,
):
    draft = await draft_for(app, workflow_id)
    batch = str(batch_id)
    case_ids = sorted(set(selected_cases))
    request_key = json.dumps(
        [
            requested_version,
            case_ids,
            "manual",
            target,
            expected_revision,
            expected_draft_updated_ts,
        ]
        if target is not None
        else [requested_version, case_ids]
        if mode == "full"
        else [requested_version, case_ids, mode]
    )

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
    if prior is not None:
        return {"batch_id": batch, "attempts": prior}

    if (
        requested_version is None
        and expected_draft_updated_ts is not None
        and draft.updated_ts != expected_draft_updated_ts
    ):
        raise HTTPException(409, "Workflow draft changed. Refresh before running this node.")
    await reconcile(app, workflow_id)
    try:
        version = await frozen_definition(
            app,
            workflow_id,
            draft,
            requested_version,
            target=target,
            case_id=case_ids[0] if target is not None else None,
            case_revision=expected_revision,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not any(is_task_node(n) for n in version.graph.nodes):
        raise HTTPException(422, "This version has no runnable nodes")
    if target is not None and not any(
        n.id == target and is_task_node(n) for n in version.graph.nodes
    ):
        raise HTTPException(422, "This node is not runnable in the selected version")
    if target is not None and requested_version is None:
        current = await draft_for(app, workflow_id)
        if current.updated_ts != draft.updated_ts or current.graph != draft.graph:
            raise HTTPException(409, "Workflow draft changed. Refresh before running this node.")
    version.graph.variable_values = {}
    version_id = version.version_id

    async def write(conn):
        prior = await existing(conn)
        if prior is not None:
            return prior
        if target is not None and requested_version is None:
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
        cases = {row["case_id"]: row for row in await case_rows(conn, workflow_id, draft)}
        if not set(case_ids) <= cases.keys():
            raise HTTPException(404, "Case not found")
        stored = await fetch(
            conn, "SELECT definition_json FROM case_versions WHERE version_id=?", (version_id,)
        )
        if stored:
            frozen = WorkflowGraph.model_validate_json(stored[0][0])
        else:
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
        attempts = []
        for cid in case_ids:
            case = cases[cid]
            revision = str(case["revision"])
            if expected_revision is not None and revision != expected_revision:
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
                raise HTTPException(409, "Another run is already active for this version and Case")
            if active and active[0][2] != revision:
                raise HTTPException(
                    409, "An earlier revision of this Case is already running this version"
                )
            aid = active[0][0] if active else str(uuid.uuid4())
            attempts.append({"case_id": cid, "attempt_id": aid, "version_id": version_id})
            if active:
                continue
            new_attempts.append(aid)
            overrides = (
                default_values_by_key(draft.graph) if cid == DEFAULT_CASE else case["values"]
            )
            values = {}
            for name, declaration in frozen.variables.items():
                key = case_variable_key(name, declaration)
                if key in overrides:
                    values[name] = overrides[key]
            await conn.execute(
                "INSERT INTO case_attempts (attempt_id,workflow_id,case_id,version_id,batch_id,"
                "case_revision,values_json,state,created_ts,mode,target_node_id) VALUES (?,?,?,?,?,?,?,'queued',?,?,?)",
                (
                    aid,
                    workflow_id,
                    cid,
                    version_id,
                    batch,
                    revision,
                    json.dumps(values),
                    time.time(),
                    mode,
                    target,
                ),
            )
        await conn.execute(
            "INSERT INTO case_batches VALUES (?,?,?,?)",
            (workflow_id, batch, request_key, json.dumps(attempts)),
        )
        return attempts

    attempts = await app.state.db.write(write)
    if timing and new_attempts:
        from hololab.gateway.run_timing import remember_case_timing

        remember_case_timing(app, new_attempts[0], timing)
    app.state.case_wake.set()
    return {"batch_id": batch, "attempts": attempts}
