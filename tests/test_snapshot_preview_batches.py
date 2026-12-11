import asyncio
import collections
import threading
import time
from types import SimpleNamespace

import pytest
from anyio import CapacityLimiter

from hololab.gateway.handle_summary import HandleSummaryCache
from hololab.gateway.workflows import _preview_facts, _snapshot_preview_facts


@pytest.mark.asyncio
async def test_snapshot_preview_batches_share_the_existing_budget_and_preserve_aliases(monkeypatch):
    cache = HandleSummaryCache()
    cache.preview_workers = CapacityLimiter(2)
    calls = collections.Counter()
    lock = threading.Lock()
    active = 0
    max_active = 0

    def probe(handle, *, dim_labels):
        nonlocal active, max_active
        with lock:
            calls[handle.handle_id] += 1
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.005)
        with lock:
            active -= 1
        return {"element_count": int(handle.handle_id)}

    monkeypatch.setattr(cache, "get_or_compute", probe)
    handles = [SimpleNamespace(handle_id=str(i), tags=["text"], deleted_ts=None) for i in range(13)]
    scoped = {"empty": [], **{f"slot-{i}": [("out", h, ["item"])] for i, h in enumerate(handles)}}
    scoped["alias"] = [("ref", handles[1], ["item"])]
    expected = await _preview_facts(scoped, cache)
    calls.clear()
    observed, other = await asyncio.gather(
        _snapshot_preview_facts(scoped, cache),
        _preview_facts({"other": [("out", handles[0], None)]}, cache),
    )
    assert expected == observed
    assert other["other"]["out"]["element_count"] == 0
    assert max_active == 2
    assert calls == {"0": 2, **{str(i): 1 for i in range(1, 13)}}
    assert active == 0 and cache.preview_workers.borrowed_tokens == 0


@pytest.mark.asyncio
async def test_snapshot_preview_batches_propagate_probe_failure_and_release_budget(monkeypatch):
    cache = HandleSummaryCache()
    failure = RuntimeError("original probe failure")
    handles = [SimpleNamespace(handle_id=str(i), tags=[], deleted_ts=None) for i in range(12)]
    scoped = {h.handle_id: [("out", h, None)] for h in handles}

    def probe(handle, *, dim_labels):
        if handle.handle_id == "0":
            raise failure
        return {}

    monkeypatch.setattr(cache, "get_or_compute", probe)
    with pytest.raises(RuntimeError) as caught:
        await _snapshot_preview_facts(scoped, cache)
    assert caught.value is failure
    assert cache.preview_workers.borrowed_tokens == 0
