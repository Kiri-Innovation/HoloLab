import asyncio
from collections import defaultdict

import pytest

from hololab.gateway.preview_work import PreviewWorkBudget


@pytest.mark.asyncio
async def test_run_keeps_preview_slot_and_releases_budget_on_cancellation():
    entered = defaultdict(asyncio.Event)
    release = defaultdict(asyncio.Event)

    async def app(scope, receive, send):
        path = scope["path"]
        entered[path].set()
        await release[path].wait()

    budget = PreviewWorkBudget(app)
    prepare = "/api/workflows/workflow/prepare"
    preview = [f"/api/handles/{i}/summary" for i in range(3)]
    health = "/api/health"

    def invoke(method, path):
        return asyncio.create_task(budget({"type": "http", "method": method, "path": path}, None, None))

    tasks = []
    try:
        async with asyncio.timeout(2):
            run = invoke("POST", prepare)
            tasks.append(run)
            await entered[prepare].wait()
            tasks.extend(invoke("GET", path) for path in preview)
            await entered[preview[0]].wait()
            tasks.append(invoke("GET", health))
            await entered[health].wait()
            assert not any(entered[path].is_set() for path in preview[1:])
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
            await asyncio.gather(*(entered[path].wait() for path in preview[1:]))
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert budget.active_submissions == budget.active_previews == 0
