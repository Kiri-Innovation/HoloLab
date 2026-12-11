from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from hololab.gateway.run_boundary import RunBoundary


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [
    "/api/workflows/id/prepare",
    "/api/workflows/id/cases/default/nodes/target/run",
])
async def test_run_boundary_requires_same_origin_and_preserves_route_timing(path):
    app = FastAPI()
    gateway = SimpleNamespace(state=SimpleNamespace(run_timing_enabled=True))
    app.add_middleware(RunBoundary, gateway=gateway)

    @app.post(path)
    async def prepare():
        from fastapi.responses import JSONResponse
        return JSONResponse({"ok": True}, headers={"Server-Timing": "gateway;dur=1"})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://local") as client:
        headers = {"x-hololab-timing-id": "b0626f1d-5b57-4945-a1ba-5d2b632d75f8"}
        for origin, expected in (("http://local", True), ("http://other", False)):
            response = await client.post(path, headers={**headers, "Origin": origin})
            assert response.json() == {"ok": True}
            assert response.headers.get_list("server-timing")[0] == "gateway;dur=1"
            assert ("gateway_total;dur=" in response.headers["server-timing"]) is expected
