"""Timing at the Gateway ASGI boundary for sampled browser submissions."""

import time

from starlette.requests import Request

from hololab.gateway.run_timing import browser_timing_id, valid_uuid
from hololab.logging import get_logger

log = get_logger("gateway.run_boundary")


def submission_kind(parts):
    if parts[1:3] != ["api", "workflows"]:
        return None
    if len(parts) == 5 and parts[4] == "prepare":
        return "prepare"
    if len(parts) == 6 and parts[4] == "dispatch":
        return "dispatch"
    if len(parts) == 9 and parts[4] == "cases" and parts[6] == "nodes" and parts[8] == "run":
        return "case_node"
    return None


class RunBoundary:
    def __init__(self, app, gateway):
        self.app = app
        self.gateway = gateway

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        entered = time.perf_counter()
        received_ts = time.time()
        parts = scope["path"].split("/")
        kind = submission_kind(parts)
        if kind is None:
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        timing_id = browser_timing_id(self.gateway, request)
        if timing_id is None:
            await self.app(scope, receive, send)
            return
        request_id = request.headers.get(
            "x-hololab-case-batch" if kind == "case_node" else "x-request-id"
        )

        async def timed_send(message):
            if message["type"] != "http.response.start":
                await send(message)
                return
            elapsed_ms = (time.perf_counter() - entered) * 1000
            headers = list(message.get("headers", ()))
            headers.append((b"server-timing", f"gateway_total;dur={elapsed_ms:.1f}".encode()))
            response_ts = time.time()
            await send({**message, "headers": headers})
            log.info(
                "run ASGI response",
                timing_id=timing_id,
                request_id=request_id if valid_uuid(request_id) else None,
                kind=kind,
                status=message["status"],
                received_ts=received_ts,
                response_ts=response_ts,
                gateway_total_ms=round(elapsed_ms, 1),
                response_send_ms=round((time.time() - response_ts) * 1000, 1),
            )

        await self.app(scope, receive, timed_send)
