"""Case revisions and execution attempts over immutable workflow definitions."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Literal

from anyio import to_thread
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr

from hololab.gateway.conditional import active_task_node_ids, resolve_graph_routing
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


async def case_rows(conn, workflow_id):
    rows = await fetch(
        conn,
        "SELECT case_id,name,values_json,revision FROM workflow_cases "
        "WHERE workflow_id=? ORDER BY position",
        (workflow_id,),
    )
    return [
        {"case_id": cid, "name": name, "values": json.loads(values), "revision": rev}
        for cid, name, values, rev in rows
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
        rows = await case_rows(conn, workflow_id)
        require_unique_name(rows, name)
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
        source = next((row for row in rows if row["case_id"] == source_id), None)
        if source_id is not None and source is None:
            raise HTTPException(404, "Source Case not found")
        cid = str(uuid.uuid4())
        values = source["values"] if source else {}
        await conn.execute(
            "INSERT INTO workflow_cases "
            "SELECT ?, ?, ?, ?, 0, COALESCE(MAX(position) + 1, 0) "
            "FROM workflow_cases WHERE workflow_id=?",
            (cid, workflow_id, name, json.dumps(values), workflow_id),
        )
        return {"case_id": cid, "name": name, "values": values, "revision": 0}

    async with app.state.workflows.case_write_lock:
        return await app.state.db.write(write)


@router.patch("/{case_id}/name")
async def rename_case(workflow_id: str, case_id: str, body: CaseName, request: Request):
    app = request.app
    await draft_for(app, workflow_id)
    name = checked_case_name(body.name)

    async def write(conn):
        rows = await case_rows(conn, workflow_id)
        if not any(row["case_id"] == case_id for row in rows):
            raise HTTPException(404, "Case not found")
        require_unique_name(rows, name, case_id)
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
async def get_cases(workflow_id: str, request: Request, all_versions: bool = False):
    app = request.app
    await draft_for(app, workflow_id)
    await reconcile(app, workflow_id)
    async with app.state.db.read() as conn:
        cases = await case_rows(conn, workflow_id)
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
    cache = _version_cache(app)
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
        for version_id, created_ts in rows:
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
            if record.recipe_key != key:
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


async def capture_optional_case_identities(app, definition, target):
    # Collect verified code identities for every online algorithm group so a
    # fresh Case version stays complete and deterministic across all its nodes.
    # Deterministic per-pack unavailability (offline node, missing pack, or
    # unsatisfied environment on an unrelated slot) leaves only that slot
    # unrecorded (and therefore never runnable unverified). Transient timeouts
    # or transport drops are NEVER swallowed into a truncated split version.
    from collections import defaultdict

    from hololab.package_identity import package_key

    get_session = getattr(app.state.registry, "get_session", None)
    groups = defaultdict(list)
    for node in definition.nodes:
        if node.kind == "algorithm" and node.assigned_node_id:
            groups[
                (node.assigned_node_id, *package_key(node.algorithm_name, node.algorithm_version))
            ].append(node)
    semaphore = asyncio.Semaphore(OPTIONAL_IDENTITY_CONCURRENCY)
    transient_failures: list[str] = []

    async def collect(nodes):
        representative = next((node for node in nodes if node.id == target), nodes[0])
        if representative.id != target:
            if callable(get_session) and get_session(representative.assigned_node_id) is None:
                return
            async with semaphore:
                try:
                    async with asyncio.timeout(OPTIONAL_IDENTITY_TIMEOUT_S):
                        await capture_code_identities(app, definition, required={representative.id})
                except ValueError:
                    # Deterministic unavailability (e.g. retired pack or unsatisfied env on an unrelated node).
                    return
                except HTTPException as exc:
                    if exc.status_code in (502, 503, 504):
                        transient_failures.append(
                            f"{representative.algorithm_name}@{representative.algorithm_version} ({exc.status_code})"
                        )
                        return
                    return
                except (TimeoutError, ConnectionError) as exc:
                    transient_failures.append(
                        f"{representative.algorithm_name}@{representative.algorithm_version} ({type(exc).__name__})"
                    )
                    return
        if representative.code_identity:
            for node in nodes:
                if node is not representative:
                    node.code_identity = {
                        **representative.code_identity,
                        "effective_params": node.params,
                    }

    await asyncio.gather(*(collect(nodes) for nodes in groups.values()))
    if transient_failures:
        sample = ", ".join(sorted(transient_failures)[:3])
        extra = f" 等 {len(transient_failures)} 项" if len(transient_failures) > 3 else ""
        raise ValueError(
            f"采集工作流其余节点的代码身份超时或连接中断（{sample}{extra}），为避免生成不完整或重复分裂的版本已中止提交，请稍后重试。"  # noqa: RUF001
        )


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
    # Code identity contains effective parameters and may include diagnostic
    # metadata. Only the content hash belongs to the version identity.
    identity = definition.model_dump(mode="json", exclude={"variable_values", "case_preview_nodes"})
    for node in identity["nodes"]:
        node["code_identity"] = (node.get("code_identity") or {}).get("sha256")
        node.pop("position", None)
        node.pop("preview_open", None)
    return VersionDefinition(
        digest([workflow_id, identity]),
        definition,
        time.time(),
        binding_revision=binding_revision,
        catalog=catalog,
        live_code_identities=live_code_identities,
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
        workflow_id, request.app, body.batch_id, body.version_id, body.case_ids, body.mode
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
        cases = {row["case_id"]: row for row in await case_rows(conn, workflow_id)}
    if case_id not in cases:
        raise HTTPException(404, "Case not found")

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
    timing=None,
):
    draft = await draft_for(app, workflow_id)
    wf_files = getattr(app.state.workflows, "workflow_files", None)
    draft_file_token = (
        wf_files.cached_file_token(workflow_id, draft.updated_ts) if wf_files is not None else None
    )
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
    pre_required_nodes: set[str] | None = None
    single_case_values: dict | None = None
    if requested_version is None and any(
        n.kind == "intrinsic" and n.operation == "if" for n in draft.graph.nodes
    ):
        async with app.state.db.read() as conn:
            pre_cases = {row["case_id"]: row for row in await case_rows(conn, workflow_id)}
        if not set(case_ids) <= pre_cases.keys():
            raise HTTPException(404, "Case not found")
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
            c_routing = resolve_graph_routing(draft.graph, variable_values=cvals)
            union_active.update(c_routing.active_nodes)
        if target is None:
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
        cases = {row["case_id"]: row for row in await case_rows(conn, workflow_id)}
        if not set(case_ids) <= cases.keys():
            raise HTTPException(404, "Case not found")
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
                attempts.append({"case_id": cid, "attempt_id": aid, "version_id": version_id})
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
