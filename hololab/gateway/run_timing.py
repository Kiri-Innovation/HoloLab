"""Opt-in browser diagnostics. All ingested observations are untrusted."""

import asyncio
import ipaddress
import json
import logging
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing, suppress
from pathlib import Path
from urllib.parse import urlsplit

import anyio
from fastapi import HTTPException, Request, Response
from starlette.requests import ClientDisconnect

log = logging.getLogger(__name__)
ROUTE = "/api/diagnostics/run-timing"
LIMIT_BYTES = 8192
LIMIT_BATCH = 12
LIMIT_ROWS = 20000
RETENTION_S = 7 * 86400
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,96}", re.ASCII)
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.ASCII)
KEYS = ("workflow_id", "graph_node_id", "page_id", "operation_id")
LINKS = ("request_id", "prepare_id", "timing_id", "job_id", "snapshot_id")
METRICS = {
    "input_delay_ms",
    "click_to_save_ms",
    "save_duration_ms",
    "preparation_ms",
    "dispatch_request_ms",
    "click_to_dispatch_response_ms",
    "queueing_ms",
    "waiting_ttfb_ms",
    "download_ms",
    "gateway_ms",
    "ui_timeout_ms",
    "rest_response_to_ws_running_ms",
    "ws_running_to_dom_ms",
    "rest_response_to_dom_running_ms",
    "input_to_ws_running_ms",
    "input_to_dom_running_ms",
    "dom_commit_to_frame_ms",
    "dom_commit_to_ws_ms",
    "long_task_max_ms",
}
RESOURCE_METRICS = {
    "queueing_ms",
    "waiting_ttfb_ms",
    "download_ms",
    "response_end_to_client_ms",
    "before_dns_ms",
    "dns_ms",
    "dns_to_connect_ms",
    "connect_ms",
    "connect_to_request_ms",
    "tls_ms",
}
METRICS |= RESOURCE_METRICS | {f"prepare_{metric}" for metric in RESOURCE_METRICS}
METRICS |= {"prepare_fetch_ms", "prepare_gateway_ms"}
ENUMS = {
    "event": {"summary", "attempt", "timeout", "visual", "running", "link"},
    "outcome": {"accepted", "error", "stale", "unknown"},
    "run_path": {"case_node"},
    "prepare_source": {"cold", "warm", "inflight"},
    "visual_source": {"react_commit"},
    "ws_visibility": {"visible", "hidden", "unknown"},
    "commit_visibility": {"visible", "hidden", "unknown"},
    "frame_visibility": {"visible", "hidden", "unknown"},
}


def valid_id(value):
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


def valid_uuid(value):
    return isinstance(value, str) and UUID.fullmatch(value) is not None


def validate_event(event):
    permitted = set(KEYS + LINKS) | METRICS | ENUMS.keys() | {"attempts", "stale_retry", "dropped"}
    if type(event) is not dict or event.keys() - permitted:
        raise ValueError
    if not valid_id(event.get("graph_node_id")) or any(
        not valid_uuid(event.get(key)) for key in ("workflow_id", "page_id", "operation_id")
    ):
        raise ValueError
    if any(key in event and not valid_uuid(event[key]) for key in LINKS):
        raise ValueError
    for key, choices in ENUMS.items():
        if key in event and (type(event[key]) is not str or event[key] not in choices):
            raise ValueError
    kind = event.get("event")
    if not kind or (kind == "attempt" and "request_id" not in event):
        raise ValueError
    if kind in {"visual", "running", "link"} and "job_id" not in event:
        raise ValueError
    for key in METRICS & event.keys():
        value = event[key]
        minimum = -600000 if key.startswith("rest_response_to_") else 0
        if type(value) not in (int, float) or not minimum <= value <= 600000:
            raise ValueError
    for key, maximum in (("attempts", 2), ("dropped", 1000000)):
        if key in event and (type(event[key]) is not int or not 0 <= event[key] <= maximum):
            raise ValueError
    if "stale_retry" in event and type(event["stale_retry"]) is not bool:
        raise ValueError


def validate(batch):
    if type(batch) is not list or not 1 <= len(batch) <= LIMIT_BATCH:
        raise ValueError
    accepted = []
    for event in batch:
        try:
            validate_event(event)
        except ValueError:
            continue
        accepted.append(event)
    return accepted, len(batch) - len(accepted)


def local_query(request):
    try:
        local_peer = ipaddress.ip_address(request.client.host).is_loopback
    except (AttributeError, ValueError):
        return False
    return (
        local_peer
        and request.url.hostname in {"localhost", "127.0.0.1", "::1"}
        and not any(key == "forwarded" or key.startswith("x-forwarded-") for key in request.headers)
        and request.headers.get("sec-fetch-site", "none") in {"none", "same-origin"}
    )


def same_origin(request):
    try:
        origin = urlsplit(request.headers.get("origin", ""))
        host = urlsplit("//" + request.headers.get("host", ""))
        default_port = 443 if request.url.scheme == "https" else 80
        return (
            request.headers.get("sec-fetch-site", "same-origin") == "same-origin"
            and origin.scheme == request.url.scheme
            and origin.hostname is not None
            and origin.hostname == host.hostname
            and (origin.port or default_port) == (host.port or default_port)
            and not (origin.path or origin.query or origin.fragment or origin.username)
        )
    except ValueError:
        return False


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.busy = False
        self.worker: asyncio.Task | None = None
        self.reader_busy = False
        self.writer: sqlite3.Connection | None = None
        self.outcomes = Counter()
        self.last_warning = {}
        self.window = -1
        self.requests = 0
        self.queries = 0
        self.pages = {}
        self.receiving = 0

    def allow(self, *, query=False):
        window = int(time.monotonic() // 60)
        if window != self.window:
            self.window, self.requests, self.queries = window, 0, 0
            self.pages.clear()
        if query:
            if self.queries >= 30:
                return False
            self.queries += 1
        else:
            if self.requests >= 90:
                return False
            self.requests += 1
        return True

    def quota_retry(self):
        return {"Retry-After": str(max(1, 60 - int(time.monotonic() % 60)))}

    def record(self, status, reason, accepted, rejected, inserted, events=()):
        self.outcomes[reason] += 1
        self.outcomes["accepted_events"] += accepted
        self.outcomes["rejected_events"] += rejected
        self.outcomes["inserted_events"] += inserted
        # Successful entries are rate-bounded. Sample failures even when
        # malformed requests never reach the rate limiter.
        now = time.monotonic()
        if status >= 400 and now - self.last_warning.get(reason, -60) < 15:
            return
        if status >= 400:
            self.last_warning[reason] = now
        from hololab.logging import get_logger

        logger = get_logger("gateway.run_timing")
        emit = logger.warning if status >= 400 or rejected else logger.info
        ids = sorted({event["request_id"] for event in events if "request_id" in event})[:3]
        operations = sorted({event["operation_id"] for event in events})[:3]
        emit(
            "browser timing upload",
            status=status,
            reason=reason,
            accepted=accepted,
            rejected=rejected,
            inserted=inserted,
            request_ids=ids,
            operation_ids=operations,
        )

    def allow_pages(self, pages):
        if any(self.pages.get(page, 0) >= 20 for page in pages):
            return False
        for page in pages:
            self.pages[page] = self.pages.get(page, 0) + 1
        return True

    async def run(self, fn, *args):
        if self.busy:
            raise HTTPException(429, "writer_busy", headers={"Retry-After": "1"})
        self.busy = True

        async def execute():
            try:
                return await asyncio.to_thread(fn, *args)
            except (OSError, sqlite3.Error):
                log.warning("Run timing storage unavailable")
                raise HTTPException(
                    503, "storage_unavailable", headers={"Retry-After": "1"}
                ) from None
            finally:
                self.busy = False

        task = self.worker = asyncio.create_task(execute())
        # A disconnected caller must not release admission while its thread still runs.
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(
                lambda future: future.exception() if not future.cancelled() else None
            )
            raise

    def open(self):
        # Writes and setup use one serialized connection. Keeping its WAL
        # open lets read-only connections use existing sidecars.
        if self.writer is not None:
            return self.writer
        with suppress(FileExistsError):
            self.path.touch(mode=0o600, exist_ok=False)
        conn = sqlite3.connect(self.path, timeout=0.2, check_same_thread=False)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA journal_size_limit=8388608")
            conn.execute("PRAGMA max_page_count=8192")
            conn.execute("""CREATE TABLE IF NOT EXISTS timings (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, received REAL NOT NULL,
                workflow_id TEXT NOT NULL, graph_node_id TEXT NOT NULL,
                page_id TEXT NOT NULL, operation_id TEXT NOT NULL,
                request_id TEXT NOT NULL, kind TEXT NOT NULL, job_id TEXT,
                payload TEXT NOT NULL,
                UNIQUE(workflow_id, graph_node_id, page_id, operation_id, kind, request_id)
            )""")
        except BaseException:
            conn.close()
            raise
        self.writer = conn
        return conn

    def close(self):
        if self.writer is not None:
            self.writer.close()
            self.writer = None

    async def read(self, filters, before, limit):
        if self.reader_busy:
            raise HTTPException(429, "Diagnostics reader busy")
        self.reader_busy = True

        async def execute():
            try:
                return await asyncio.to_thread(self.query, filters, before, limit)
            except sqlite3.Error:
                raise HTTPException(503, "Diagnostics read unavailable") from None
            finally:
                self.reader_busy = False

        task = asyncio.create_task(execute())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(
                lambda future: future.exception() if not future.cancelled() else None
            )
            raise

    def prune(self, conn):
        conn.execute("DELETE FROM timings WHERE received < ?", (time.time() - RETENTION_S,))

    def maintain(self):
        if self.path.exists():
            with self.open() as conn:
                self.prune(conn)

    def write(self, events):
        inserted = 0
        with self.open() as conn:
            self.prune(conn)
            for event in events:
                kind = event["event"]
                request_key = event.get("request_id", "") if kind == "attempt" else ""
                payload = json.dumps(event, allow_nan=False, separators=(",", ":"))
                inserted += conn.execute(
                    """INSERT INTO timings
                    (received, workflow_id, graph_node_id, page_id, operation_id,
                     request_id, kind, job_id, payload)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(workflow_id, graph_node_id, page_id, operation_id, kind, request_id)
                    DO NOTHING""",
                    (
                        time.time(),
                        *(event[key] for key in KEYS),
                        request_key,
                        kind,
                        event.get("job_id"),
                        payload,
                    ),
                ).rowcount
            conn.execute(
                """DELETE FROM timings WHERE seq <= (
                SELECT seq FROM timings ORDER BY seq DESC LIMIT 1 OFFSET ?
            )""",
                (LIMIT_ROWS,),
            )
        return inserted

    def query(self, filters, before, limit):
        if not self.path.exists():
            return []
        clauses = ["received >= ?", "seq < ?"]
        args = [time.time() - RETENTION_S, before]
        for name, value in filters.items():
            if name in LINKS:
                # Return timeout, summary and sibling attempts for the operation
                # containing the selected request/job, including facts without IDs.
                field = "m.job_id" if name == "job_id" else f"json_extract(m.payload, '$.{name}')"
                clauses.append(f"""EXISTS (
                    SELECT 1 FROM timings m WHERE m.workflow_id = timings.workflow_id
                    AND m.graph_node_id = timings.graph_node_id
                    AND m.page_id = timings.page_id AND m.operation_id = timings.operation_id
                    AND m.received >= ? AND {field} = ?
                )""")
                args.extend((time.time() - RETENTION_S, value))
            else:
                clauses.append(f"{name} = ?")
                args.append(value)
        with closing(
            sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.2)
        ) as conn:
            deadline = time.monotonic() + 0.3
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            return [
                {"cursor": seq, "received_ts": ts, **json.loads(payload)}
                for seq, ts, payload in conn.execute(
                    f"SELECT seq, received, payload FROM timings WHERE {' AND '.join(clauses)} "
                    "ORDER BY seq DESC LIMIT ?",
                    (*args, limit),
                )
            ]


async def verified_submissions(app, rows):
    """Link browser claims to the existing gateway receipt and job without changing either."""
    claims = {
        (row["request_id"], row["workflow_id"], row["graph_node_id"])
        for row in rows
        if row.get("request_id")
    }
    db = getattr(app.state, "db", None)
    if not claims or db is None:
        return []
    ids = sorted({key[0] for key in claims})
    placeholders = ",".join("?" for _ in ids)
    async with (
        db.read() as conn,
        conn.execute(
            f"""SELECT e.request_id, j.workflow_id, j.graph_node_id, j.job_id, j.node_id,
                   j.state, j.started_ts, j.updated_ts
            FROM execution_submissions e JOIN jobs j
            ON j.job_id = CASE WHEN json_valid(json_extract(e.response_json, '$.body'))
                THEN json_extract(json_extract(e.response_json, '$.body'), '$.job_id') END
            WHERE e.request_id IN ({placeholders})
            UNION
            SELECT a.batch_id, j.workflow_id, j.graph_node_id, j.job_id, j.node_id,
                   j.state, j.started_ts, j.updated_ts
            FROM case_attempts a JOIN jobs j ON j.snapshot_id=a.snapshot_id
              AND j.workflow_id=a.workflow_id AND j.graph_node_id=a.target_node_id
              AND j.parent_job_id IS NULL
            WHERE a.batch_id IN ({placeholders})""",
            (*ids, *ids),
        ) as cursor,
    ):
        matches = await cursor.fetchall()
    labels = (
        "request_id",
        "workflow_id",
        "graph_node_id",
        "job_id",
        "compute_node_id",
        "state",
        "started_ts",
        "updated_ts",
    )
    return [dict(zip(labels, row, strict=True)) for row in matches if tuple(row[:3]) in claims]


def browser_timing_id(app, request):
    if not getattr(app.state, "run_timing_enabled", False):
        return None
    value = request.headers.get("x-hololab-timing-id")
    return value if valid_uuid(value) and same_origin(request) else None


def case_timing_request(app, request, batch_id):
    timing_id = browser_timing_id(app, request)
    if (
        timing_id
        and request.headers.get("x-hololab-run-timing") == "1"
        and request.query_params.get("hl_timing") == timing_id
        and request.headers.get("x-hololab-case-batch") == batch_id
        and valid_uuid(batch_id)
    ):
        return timing_id, batch_id, time.monotonic()
    return None


def remember_case_timing(app, attempt_id, timing):
    pending = getattr(app.state, "case_run_timings", None)
    if pending is None:
        pending = app.state.case_run_timings = {}
    if len(pending) >= 128:
        pending.pop(next(iter(pending)))
    pending[attempt_id] = timing


def take_case_timing(app, attempt_id):
    pending = getattr(app.state, "case_run_timings", None)
    timing = pending.pop(attempt_id, None) if pending else None
    if timing and time.monotonic() - timing[2] < 600:
        return timing
    return None


def queue_job_link(app, request, job_id):
    timing_id = browser_timing_id(app, request)
    request_id = request.headers.get("x-request-id")
    if (
        timing_id
        and request.headers.get("x-hololab-run-timing") == "1"
        and timing_id == request.query_params.get("hl_timing")
        and valid_uuid(request_id)
    ):
        asyncio.get_running_loop().call_soon(
            publish_job_link, app.state.hub, timing_id, request_id, job_id
        )


def publish_job_link(hub, timing_id, request_id, job_id):
    from hololab.logging import get_logger
    from hololab.protocol.envelope import encode

    get_logger("gateway.run_timing").info(
        "browser dispatch link", timing_id=timing_id, request_id=request_id, job_id=job_id
    )
    hub.broadcast(encode("run_timing_link", {"timing_id": timing_id, "job_id": job_id}))


def install(app, path, enabled):
    app.state.run_timing_enabled = enabled
    store = Store(path.with_name("run-timing.sqlite"))

    @app.get(ROUTE + "/enabled")
    async def configuration(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return {"enabled": enabled}

    @app.post(ROUTE, status_code=204)
    async def ingest(request: Request):
        events = []
        rejected = 0
        try:
            body = await receive(request)
            try:
                # All accepted integers are small. Keep an oversized number
                # local to its invalid event instead of failing JSON decoding
                # for valid neighbors in the batch.
                parsed = json.loads(
                    body, parse_int=lambda value: int(value) if len(value) <= 16 else None
                )
                events, rejected = validate(parsed)
            except (ValueError, RecursionError):
                raise HTTPException(422, "invalid_batch") from None
            if not events:
                raise HTTPException(422, "invalid_events")
            if not store.allow_pages({event["page_id"] for event in events}):
                raise HTTPException(429, "page_quota", headers=store.quota_retry())
            inserted = await store.run(store.write, events)
        except HTTPException as exc:
            store.record(exc.status_code, exc.detail, 0, rejected, 0, events)
            raise
        status = 200 if rejected else 204
        store.record(
            status, "partial" if rejected else "accepted", len(events), rejected, inserted, events
        )
        return Response(
            status_code=status,
            headers={
                "Cache-Control": "no-store",
                "X-HoloLab-Rejected-Events": str(rejected),
            },
        )

    async def receive(request):
        if not enabled:
            raise HTTPException(404, "disabled")
        if not same_origin(request):
            raise HTTPException(403, "origin")
        if (
            request.headers.get("content-type", "").split(";")[0].strip().lower()
            != "application/json"
        ):
            raise HTTPException(415, "content_type")
        if store.receiving >= 8:
            raise HTTPException(429, "receiver_busy", headers={"Retry-After": "1"})
        if not store.allow():
            raise HTTPException(429, "global_quota", headers=store.quota_retry())
        body = bytearray()
        store.receiving += 1
        try:
            with anyio.fail_after(3):
                async for chunk in request.stream():
                    if len(body) + len(chunk) > LIMIT_BYTES:
                        raise HTTPException(413, "body_size")
                    body.extend(chunk)
        except TimeoutError:
            raise HTTPException(408, "body_timeout") from None
        except ClientDisconnect:
            raise HTTPException(499, "client_disconnected") from None
        finally:
            store.receiving -= 1
        return body

    @app.get(ROUTE)
    async def query(request: Request):
        if not enabled or not local_query(request):
            raise HTTPException(404)
        if not store.allow(query=True):
            raise HTTPException(429)
        params = dict(request.query_params)
        try:
            limit = int(params.pop("limit", 50))
            before = int(params.pop("before", 2**63 - 1))
            if not 1 <= limit <= 100 or not 1 <= before <= 2**63 - 1:
                raise ValueError
            if params.keys() - set(KEYS + LINKS) or not all(
                valid_id(value) for value in params.values()
            ):
                raise ValueError
        except ValueError:
            raise HTTPException(422, "Invalid run timing filters") from None
        rows = await store.read(params, before, limit)
        verified = await verified_submissions(app, rows)
        return Response(
            json.dumps(
                {
                    "events": rows,
                    "transport": dict(store.outcomes),
                    "verified_submissions": verified,
                    "next_before": rows[-1]["cursor"] if len(rows) == limit else None,
                }
            ),
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    async def cleanup():
        while True:
            await asyncio.sleep(3600)
            with suppress(HTTPException):
                await store.run(store.maintain)

    @app.on_event("startup")
    async def start():
        if enabled or store.path.exists():
            # Initialize an existing file before reads can be served.
            with suppress(HTTPException):
                await store.run(store.maintain)
            app.state.run_timing_cleanup = asyncio.create_task(cleanup())

    @app.on_event("shutdown")
    async def stop():
        if task := getattr(app.state, "run_timing_cleanup", None):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if store.worker is not None:
                await asyncio.gather(store.worker, return_exceptions=True)
            await asyncio.to_thread(store.close)
