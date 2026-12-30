"""Gateway helpers for the Artifacts page.

The gateway is the coordinator: it holds handle metadata (via HandleBook) and
knows which node produced each row. Actual filesystem stat + rm happens on
the node — the gateway sends a batched WS request and awaits the reply
(see ``handle_check_req`` / ``artifact_delete_req`` in the protocol).

Two derived states are computed here, without going to disk:

    ``deleted``  — DB row has a non-null ``deleted_ts``. This means the
                   Artifacts page (or an agent) explicitly cleaned the
                   artifact via the dedicated flow. We keep the row so
                   past run history stays coherent.
    ``pending``  — Live liveness wasn't requested. Callers that opt in
                   with ``?check=1`` on the REST endpoint get one of
                   ``alive`` / ``incomplete`` / ``dead`` per row instead.

Grouping / summary rollups live here rather than in ``app.py`` so the API
surface stays a thin transport shell.
"""

from __future__ import annotations

import asyncio
import posixpath
import time
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from anyio import to_thread
from fastapi import HTTPException

from hololab.gateway.handles import Handle
from hololab.protocol import (
    ArtifactDeleteReq,
    HandleCheckItem,
    HandleCheckReq,
)
from hololab.protocol.envelope import encode

# Public state vocabulary — the frontend expects exactly these strings.
State = Literal["alive", "incomplete", "dead", "deleted", "pending"]

# How long to wait for a node to answer a batched liveness request. Node
# does stat() per handle; hundreds of stats in a burst are still cheap.
DEFAULT_CHECK_TIMEOUT_S = 8.0

# How long to wait for a single artifact delete. rm -rf on a big model
# directory can genuinely take several seconds; we cap generously.
DEFAULT_DELETE_TIMEOUT_S = 30.0


@dataclass
class ArtifactRow:
    """One row rendered by the Artifacts page.

    Kept intentionally flat so the JSON encoder doesn't have to know about
    nested Handle vs Job details — the endpoint layer just dumps this to
    the client.
    """

    handle_id: str
    node_id: str
    node_name: str | None
    workflow_id: str | None
    workflow_name: str | None
    snapshot_id: str | None
    job_id: str | None
    algorithm_name: str | None
    algorithm_version: str | None
    output_port_name: str | None
    tags: list[str]
    storage: str
    path: str
    size_bytes: int | None
    created_ts: float
    deleted_ts: float | None
    state: State
    # Populated only when the caller asked for a live check AND the node
    # returned data for this row. May stay None even when the check ran
    # (e.g. the node timed out) — the state is what drives the UI.
    live_size_bytes: int | None = None
    live_mtime: float | None = None


def derived_state(handle: Handle) -> State:
    """DB-cheap state derivation — no filesystem access.

    Used by list endpoints that don't opt into ``?check=1``. Also the
    fallback state when a live check times out for a specific handle.
    """

    return "deleted" if handle.deleted_ts is not None else "pending"


async def await_reply(
    app: Any,
    pending_dict_name: str,
    req_id: str,
    *,
    timeout_s: float,
) -> dict[str, Any]:
    """Small wrapper around the pending-future protocol.

    ``pending_dict_name`` is the attribute on ``app.state`` that holds
    the ``dict[req_id, Future]`` map. This helper centralises the
    "install + await + cleanup" boilerplate so REST endpoints stay
    linear.
    """

    loop = asyncio.get_running_loop()
    fut: asyncio.Future[dict[str, Any]] = loop.create_future()
    getattr(app.state, pending_dict_name)[req_id] = fut
    try:
        return await asyncio.wait_for(fut, timeout=timeout_s)
    finally:
        getattr(app.state, pending_dict_name).pop(req_id, None)


async def check_handles_live(
    app: Any,
    node_session: Any,
    handles: list[Handle],
    *,
    timeout_s: float = DEFAULT_CHECK_TIMEOUT_S,
    item_options: dict[str, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Fire one ``handle_check_req`` batch, return {handle_id: result-dict}.

    Skips handles marked ``deleted`` — those don't need a stat, the DB is
    already authoritative. Returns an empty dict if the node isn't online
    (caller falls back to DB-derived state).
    """

    live_targets = [h for h in handles if h.deleted_ts is None]
    if not live_targets or node_session is None:
        return {}

    req_id = str(uuid.uuid4())
    opts_map = item_options or {}
    payload = HandleCheckReq(
        req_id=req_id,
        handles=[
            HandleCheckItem(
                handle_id=h.handle_id,
                path=h.path,
                storage=h.storage,
                **opts_map.get(h.handle_id, {}),
            )
            for h in live_targets
        ],
    )
    # Install BEFORE sending — see delete_artifact for the same
    # ordering rationale.
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[dict[str, Any]] = loop.create_future()
    app.state.pending_handle_checks[req_id] = fut

    frame = encode("handle_check_req", payload, v=node_session.protocol_v)
    try:
        async with node_session.send_lock:
            await node_session.ws.send_text(frame)
    except Exception:
        app.state.pending_handle_checks.pop(req_id, None)
        return {}  # node dropped the frame; UI shows ``pending`` for these

    try:
        resp = await asyncio.wait_for(fut, timeout=timeout_s)
    except asyncio.TimeoutError:
        app.state.pending_handle_checks.pop(req_id, None)
        return {}

    return {row["handle_id"]: row for row in resp.get("results", [])}


async def _covered_handle_ids(conn: Any, allocation: Handle) -> list[str]:
    """Return every handle_id on ``allocation.node_id`` covered by ``allocation``.

    Matches :meth:`ArtifactIndex.covered` exactly using lexical posixpath
    normalization, without loading the full jobs/handles index into memory.
    """
    norm = posixpath.normpath(allocation.path)
    if allocation.storage == "dir":
        prefix = norm.rstrip("/") + "/"
        async with conn.execute(
            "SELECT handle_id, path FROM handles WHERE node_id=? "
            "AND (path=? OR substr(path, 1, ?)=? OR instr(path, '//')>0 OR instr(path, '/.')>0)",
            (allocation.node_id, norm, len(prefix), prefix),
        ) as cur:
            rows = await cur.fetchall()
        return [
            hid
            for hid, raw_path in rows
            if posixpath.normpath(raw_path) == norm
            or posixpath.normpath(raw_path).startswith(prefix)
        ]
    async with conn.execute(
        "SELECT handle_id, path FROM handles WHERE node_id=? "
        "AND (path=? OR instr(path, '//')>0 OR instr(path, '/.')>0)",
        (allocation.node_id, norm),
    ) as cur:
        rows = await cur.fetchall()
    return [hid for hid, raw_path in rows if posixpath.normpath(raw_path) == norm]


async def delete_artifact(
    app: Any,
    node_session: Any,
    handle: Handle,
    *,
    timeout_s: float = DEFAULT_DELETE_TIMEOUT_S,
    excluding_snapshot: str | None = None,
    preclaimed: bool = False,
) -> dict[str, Any]:
    """One guarded cleanup path for single, bulk and snapshot deletion.

    Failed/offline RPCs leave both the address records and membership intact
    for retry. Acknowledged removal tombstones every covered address, including
    shard outputs and synthetic input views, and invalidates their caches.
    """
    from hololab.gateway.artifact_lifecycle import ArtifactIndex

    async with app.state.db.artifact_cleanup():
        if preclaimed:
            async with (
                app.state.db.read() as conn,
                conn.execute(
                    "SELECT deleted_ts FROM handles WHERE handle_id=?", (handle.handle_id,)
                ) as cur,
            ):
                row = await cur.fetchone()
            if row is not None and row[0] is not None:
                return {"freed_bytes": 0, "handle_id": handle.handle_id}
            if node_session is None:
                raise HTTPException(409, f"producing node {handle.node_id!r} is not connected")
        else:
            async with app.state.db.artifact_mutation():
                index = await ArtifactIndex.load(app.state.db)
                handle = index.handles.get(handle.handle_id, handle)
                handle = index.canonical(handle)
                if handle.deleted_ts is not None:
                    return {"freed_bytes": 0, "handle_id": handle.handle_id}
                await to_thread.run_sync(
                    lambda: index.assert_deletable(handle, excluding_snapshot=excluding_snapshot)
                )
                if node_session is None:
                    raise HTTPException(409, f"producing node {handle.node_id!r} is not connected")
                from hololab.gateway.artifact_lifecycle import claim_cleanup

                await claim_cleanup(app.state.db, [handle])

        # Node progress/log writes must remain free to drain while waiting for
        # its ACK on the same websocket. Durable claims reject new references.
        resp = await _delete_artifact_rpc(app, node_session, handle, timeout_s=timeout_s)
        ts = now_ts()

        async def mark(conn):
            covered_ids = await _covered_handle_ids(conn, handle)
            if handle.handle_id not in covered_ids:
                covered_ids.append(handle.handle_id)
            await conn.executemany(
                "UPDATE handles SET deleted_ts=? WHERE handle_id=?",
                [(ts, hid) for hid in covered_ids],
            )
            await conn.executemany(
                "DELETE FROM artifact_cleanup_claims WHERE handle_id=?",
                [(hid,) for hid in covered_ids],
            )
            return covered_ids

        # Claims fence new references right up until this single serialized
        # write transaction atomically sets deleted_ts and drops the claims.
        covered_ids = await app.state.db.write(mark)
        cache = getattr(app.state, "summary_cache", None)
        if cache is not None:
            for hid in covered_ids:
                cache.invalidate(hid)
        return {**resp, "handle_id": handle.handle_id}


async def _delete_artifact_rpc(
    app: Any,
    node_session: Any,
    handle: Handle,
    *,
    timeout_s: float = DEFAULT_DELETE_TIMEOUT_S,
) -> dict[str, Any]:
    """Issue one ``artifact_delete_req`` and await the ack.

    The node validates the path is under a configured root before rm.
    On success we mark the handle deleted in the DB — the row survives
    for history.
    """

    if handle.job_id is None:
        async with (
            app.state.db.read() as conn,
            conn.execute(
                "SELECT 1 FROM constant_materializations cm JOIN snapshot_value_bindings sc ON cm.digest=sc.digest WHERE cm.handle_id=? LIMIT 1",
                (handle.handle_id,),
            ) as cur,
        ):
            referenced = await cur.fetchone()
        if referenced:
            raise HTTPException(
                status_code=409,
                detail="constant cache is referenced by a snapshot; delete its references before cleaning it",
            )
    if node_session is None:
        raise HTTPException(
            status_code=409, detail=f"producing node {handle.node_id!r} is not connected"
        )

    req_id = str(uuid.uuid4())
    payload = ArtifactDeleteReq(
        req_id=req_id,
        handle_id=handle.handle_id,
        path=handle.path,
        storage=handle.storage,
    )
    # Install the pending future BEFORE we send — otherwise a fast
    # response (or a synchronous test double) can arrive at the
    # dispatcher before the future is registered.
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[dict[str, Any]] = loop.create_future()
    app.state.pending_artifact_deletes[req_id] = fut

    frame = encode("artifact_delete_req", payload, v=node_session.protocol_v)
    try:
        try:
            async with node_session.send_lock:
                await node_session.ws.send_text(frame)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"send failed: {exc}") from exc
        try:
            resp = await asyncio.wait_for(fut, timeout=timeout_s)
        except asyncio.TimeoutError as exc:
            raise HTTPException(status_code=504, detail="node did not reply in time") from exc
        if not resp.get("ok"):
            raise HTTPException(
                status_code=502,
                detail=resp.get("error") or "node refused the delete",
            )
        return resp
    finally:
        app.state.pending_artifact_deletes.pop(req_id, None)
        if not fut.done():
            fut.cancel()


def state_from_check(resp_row: dict[str, Any] | None, handle: Handle) -> State:
    """Combine a live-check row with the DB-level ``deleted_ts`` bit.

    Rows explicitly deleted always win — the file might have been
    re-created externally but the user asked us to hide it, so we honour
    that.
    """

    if handle.deleted_ts is not None:
        return "deleted"
    if resp_row is None:
        return "pending"
    state = resp_row.get("state", "pending")
    if state in ("alive", "incomplete", "dead"):
        return state  # type: ignore[return-value]
    return "pending"


def rollup_states(rows: list[ArtifactRow]) -> dict[str, int]:
    """Count states in a row list. Used for summary + per-run badges."""

    counts: dict[str, int] = {}
    for r in rows:
        counts[r.state] = counts.get(r.state, 0) + 1
    return counts


def format_row(
    handle: Handle,
    *,
    node_name: str | None,
    workflow_id: str | None,
    workflow_name: str | None,
    snapshot_id: str | None,
    algorithm_name: str | None,
    algorithm_version: str | None,
    state: State,
    live_row: dict[str, Any] | None = None,
) -> ArtifactRow:
    """Assemble the flat wire shape from the DB pieces."""

    return ArtifactRow(
        handle_id=handle.handle_id,
        node_id=handle.node_id,
        node_name=node_name,
        workflow_id=workflow_id,
        workflow_name=workflow_name,
        snapshot_id=snapshot_id,
        job_id=handle.job_id,
        algorithm_name=algorithm_name,
        algorithm_version=algorithm_version,
        output_port_name=handle.output_port_name,
        tags=list(handle.tags),
        storage=handle.storage,
        path=handle.path,
        size_bytes=handle.size_bytes,
        created_ts=handle.created_ts,
        deleted_ts=handle.deleted_ts,
        state=state,
        live_size_bytes=(live_row or {}).get("size_bytes"),
        live_mtime=(live_row or {}).get("mtime"),
    )


def now_ts() -> float:
    """Wall clock, split out so tests can freeze time cleanly."""

    return time.time()
