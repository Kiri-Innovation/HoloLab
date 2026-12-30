"""Durable at-most-once execution submission; retries never create another run.

An interrupted pending request is reported explicitly, not silently executed
again. Configuration parsing uses a context-local token, never global state.
"""

import asyncio
import hashlib
import json
import time
from contextvars import ContextVar

from starlette.responses import JSONResponse, Response

from hololab.gateway.run_boundary import submission_kind
from hololab.gateway.run_timing import browser_timing_id, valid_uuid
from hololab.logging import get_logger
from hololab.persistence.diagnostics import current

log = get_logger("gateway.submission")

preparation_token: ContextVar[str | None] = ContextVar("preparation_token", default=None)


def install_submission_guard(app):
    locks = {}
    workflow_locks = {}

    @app.middleware("http")
    async def serialize_workflow(request, call_next):
        # The gateway owns node sessions in one event loop. Serialize all run
        # entry points through attribution, including requests with different
        # idempotency keys (and requests without a key). Base selection happens
        # inside this lock, so competing first submissions cannot both see None.
        parts = request.url.path.split("/")
        kind = submission_kind(parts)
        timing_id = (
            browser_timing_id(app, request)
            if request.method == "POST" and parts[1:3] == ["api", "workflows"] and kind
            else None
        )
        if timing_id is None:
            return await serialize(request, call_next, parts)

        metrics = {}
        token = current.set(metrics)
        started = time.monotonic()
        try:
            return await serialize(request, call_next, parts, metrics)
        finally:
            current.reset(token)
            request_id = request.headers.get(
                "X-HoloLab-Case-Batch" if kind == "case_node" else "X-Request-ID"
            )
            log.info(
                "run HTTP wait profile",
                kind=kind,
                timing_id=timing_id,
                request_id=request_id if valid_uuid(request_id) else None,
                total_ms=round((time.monotonic() - started) * 1000, 1),
                **{
                    key: round(value, 1)
                    for key, value in metrics.items()
                    if isinstance(value, (int, float))
                },
            )

    async def serialize(request, call_next, parts, metrics=None):
        applies = request.method == "POST" and (
            request.url.path.endswith("/run")
            or request.url.path.endswith("/cases/batches")
            or request.url.path.endswith("/cases/versions/reanchor")
            or request.url.path.endswith("/rollback-reanchor")
            or "/dispatch/" in request.url.path
            or "/rerun-from/" in request.url.path
        )
        binding_edit = request.method == "PATCH" and request.url.path.endswith("/device-bindings")
        adoption = request.method == "POST" and request.url.path.endswith("/adopt-run")
        if (applies or binding_edit or adoption) and len(parts) > 3 and parts[2] == "workflows":
            queued_at = time.monotonic() if metrics is not None else 0
            async with workflow_locks.setdefault(parts[3], asyncio.Lock()):
                if metrics is not None:
                    metrics["submission_lock_ms"] = (time.monotonic() - queued_at) * 1000
                return await guard(request, call_next)
        return await guard(request, call_next)

    async def guard(request, call_next):
        path = request.url.path
        applies = request.method == "POST" and (
            path.endswith("/run") or "/dispatch/" in path or "/rerun-from/" in path
        )
        if not applies:
            return await call_next(request)
        key = request.headers.get("X-Request-ID")
        token = preparation_token.set(request.headers.get("X-Preparation-Token"))
        try:
            if not key:
                return await call_next(request)
            body = await request.body()
            fingerprint = hashlib.sha256(
                path.encode()
                + request.url.query.encode()
                + body
                + (preparation_token.get() or "").encode()
            ).hexdigest()
            lock = locks.setdefault(key, asyncio.Lock())
            async with lock:
                async with app.state.db.read() as conn:
                    rows = await conn.execute_fetchall(
                        "SELECT request_fingerprint,response_json FROM execution_submissions WHERE request_id=?",
                        (key,),
                    )
                prior = rows[0] if rows else None
                if prior:
                    if prior[0] != fingerprint:
                        return JSONResponse(
                            {"detail": "Request ID was used for another submission"},
                            status_code=409,
                        )
                    if prior[1] is None:
                        return JSONResponse(
                            {
                                "detail": "Submission interrupted or pending; inspect run history before starting a new attempt"
                            },
                            status_code=409,
                        )
                    saved = json.loads(prior[1])
                    return Response(
                        saved["body"], status_code=saved["status"], media_type="application/json"
                    )

                async def claim(conn):
                    await conn.execute(
                        "INSERT INTO execution_submissions VALUES (?, ?, NULL, ?)",
                        (key, fingerprint, time.time()),
                    )

                await app.state.db.write(claim)
                response = await call_next(request)
                payload = b"".join([chunk async for chunk in response.body_iterator])
                saved = json.dumps({"status": response.status_code, "body": payload.decode()})

                async def finish(conn):
                    await conn.execute(
                        "UPDATE execution_submissions SET response_json=? WHERE request_id=?",
                        (saved, key),
                    )

                await app.state.db.write(finish)
                return Response(
                    payload, status_code=response.status_code, headers=dict(response.headers)
                )
        finally:
            preparation_token.reset(token)
