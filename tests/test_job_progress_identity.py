"""Regression test: ``job_progress`` preserves fan-out/shard identity fields."""

from __future__ import annotations

import json
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from hololab.gateway.app import _dispatch_node_frame
from hololab.gateway.jobs import Job, JobState
from hololab.gateway.registry import NodeSession
from hololab.protocol.messages import GpuInfo, JobProgress


class _CaptureHub:
    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []
        self.case_snapshots: dict[str, str] = {"snap-1": "case-a"}

    def broadcast(self, raw: str) -> None:
        self.frames.append(json.loads(raw))


@pytest.mark.asyncio
async def test_job_progress_preserves_shard_and_fanout_identity() -> None:
    ws = MagicMock()
    ws.send_text = AsyncMock()
    session = NodeSession(
        node_id="node-1",
        session_id="sess-1",
        node_name="node-1",
        ws=ws,
        advertised_url=None,
        gpu=GpuInfo(),
        packs=[],
        protocol_v=1,
        workspace_root="/tmp/unused",
    )
    shard = Job(
        job_id="shard-1",
        workflow_id="wf-1",
        snapshot_id="snap-1",
        algorithm_name="community/worker",
        algorithm_version="0.1.0",
        state=JobState.RUNNING,
        node_id="node-1",
        graph_node_id="gn-1",
        parent_job_id="parent-1",
        shard_element_id="p_0000000000000000",
        shard_element_ids=["p_0000000000000000", "p_0000000000000001"],
        expected_shards=None,
        started_ts=time.time() - 2.0,
    )
    updated_jobs: list[Job] = []
    store = MagicMock()
    store.get = AsyncMock(return_value=shard)

    async def fake_update(job: Job, _kind: str, _payload: str) -> None:
        updated_jobs.append(job)

    store.update = AsyncMock(side_effect=fake_update)
    app = MagicMock()
    app.state = MagicMock()
    hub = _CaptureHub()
    registry = MagicMock()
    handles = MagicMock()

    await _dispatch_node_frame(
        "job_progress",
        JobProgress(job_id="shard-1", current=3, total=10),
        session,
        store=store,
        handles=handles,
        hub=hub,
        registry=registry,
        logs=MagicMock(),
        app=app,
    )

    assert len(updated_jobs) == 1
    assert updated_jobs[0].parent_job_id == "parent-1"
    assert updated_jobs[0].shard_element_id == "p_0000000000000000"
    assert updated_jobs[0].shard_element_ids == ["p_0000000000000000", "p_0000000000000001"]
    assert updated_jobs[0].progress_current == 3
    assert updated_jobs[0].progress_total == 10

    assert len(hub.frames) == 1
    payload = hub.frames[0]["payload"]
    assert hub.frames[0]["kind"] == "job_update"
    assert payload["job_id"] == "shard-1"
    assert payload["state"] == "running"
    assert payload["parent_job_id"] == "parent-1"
    assert payload["shard_element_id"] == "p_0000000000000000"
    assert payload["shard_element_ids"] == ["p_0000000000000000", "p_0000000000000001"]
    assert payload["case_id"] == "case-a"
    assert payload["progress"] == {"job_id": "shard-1", "current": 3, "total": 10, "message": None}
