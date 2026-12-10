"""Regressions for the synchronous catalog work that starved reference resolution."""

from __future__ import annotations

import asyncio
import os
import time
from hololab.protocol.messages import PackInventoryEntry
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiosqlite
import pytest

from hololab.gateway.app import _resolve_handle_tags
from hololab.gateway.registry import NodeRegistry
from hololab.manifest import load_manifest
from hololab.persistence.diagnostics import current, instrument_reader, phase


async def test_concrete_handle_tags_skip_database_and_catalog():
    registry = SimpleNamespace(catalog_json=Mock(side_effect=AssertionError("catalog read")))
    jobs = SimpleNamespace(get=AsyncMock(side_effect=AssertionError("DB read")))
    tags = ["image"]
    handle = SimpleNamespace(tags=tags, job_id="job", output_port_name="out")
    result = await _resolve_handle_tags(handle, registry=registry, jobs_store=jobs, workflows=None)
    assert result == tags
    assert result is not tags


async def test_legacy_tags_follow_source_packages_from_the_producer_snapshot():
    from hololab.gateway.workflows import GraphEdge, GraphNode, WorkflowGraph

    graph = WorkflowGraph(
        nodes=[
            GraphNode(id="source", algorithm_name="demo/source", algorithm_version="1.0.0"),
            GraphNode(id="relay", algorithm_name="demo/relay", algorithm_version="1.0.0"),
            GraphNode(id="unrelated", algorithm_name="demo/unrelated", algorithm_version="1.0.0"),
        ],
        edges=[GraphEdge(
            id="wire", source="source", sourceHandle="out", target="relay", targetHandle="in"
        )],
    )
    job = SimpleNamespace(snapshot_id="snapshot", workflow_id="flow", graph_node_id="relay")
    jobs = SimpleNamespace(get=AsyncMock(return_value=job))
    workflows = SimpleNamespace(
        get_snapshot=AsyncMock(return_value=SimpleNamespace(graph=graph)),
        get_draft=AsyncMock(side_effect=AssertionError("live draft read")),
    )
    registry = SimpleNamespace(catalog_json=Mock(return_value=[
        {"name": "demo/source", "version": "1.0.0", "outputs": {"out": {"tags": ["text"]}}},
        {"name": "demo/relay", "version": "1.0.0", "outputs": {
            "out": {"tags": ["any"], "tags_from": "in"}
        }},
    ]))
    handle = SimpleNamespace(tags=["any"], job_id="job", output_port_name="out")
    assert await _resolve_handle_tags(
        handle, registry=registry, jobs_store=jobs, workflows=workflows,
    ) == ["text"]
    registry.catalog_json.assert_called_once_with(
        keys={("demo/source", "1.0.0"), ("demo/relay", "1.0.0")},
    )



def test_manifest_cache_reuses_parse_but_observes_edits_and_live_sessions(tmp_path, monkeypatch):
    path = tmp_path / "manifest.yaml"
    source = """apiVersion: hololab.dev/v1
kind: Algorithm
name: demo
version: 0.1.0
outputs:
  out:
    tags: [image]
    storage: file
runtime:
  env: test
exec:
  shell: echo hello
"""
    path.write_text(source)
    registry = NodeRegistry(None)
    pack = PackInventoryEntry(
        name="demo",
        version="0.1.0",
        manifest_hash="hash",
        manifest_path=str(path),
        source_dir=str(tmp_path),
    )
    registry._sessions["node"] = SimpleNamespace(node_id="node", packs=[pack], pack_dirs=[])
    loader = Mock(wraps=load_manifest)
    monkeypatch.setattr("hololab.manifest.load_manifest", loader)
    first = registry.catalog_json()
    # Public nested values must not mutate the cached manifest.
    first[0]["outputs"]["out"]["tags"].append("poison")
    assert registry.catalog_json()[0]["outputs"]["out"]["tags"] == ["image"]
    returned_port = registry.get_output_port_spec("demo", "0.1.0", "out")
    returned_port.tags.append("poison")
    assert registry.get_output_port_spec("demo", "0.1.0", "out").tags == ["image"]
    assert loader.call_count == 1

    old = path.stat()
    # This test exercises ctime invalidation. Some filesystems assign the
    # same ctime to writes within one clock tick; establish the precondition
    # explicitly instead of depending on how slowly preceding tests ran.
    for _ in range(100):
        path.write_text(source.replace("image", "video"))  # Same size, restored mtime.
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
        if path.stat().st_ctime_ns != old.st_ctime_ns:
            break
        time.sleep(0.002)
    assert path.stat().st_ctime_ns != old.st_ctime_ns
    assert registry.get_output_port_spec("demo", "0.1.0", "out").tags == ["video"]
    assert loader.call_count == 2
    path.unlink()
    assert registry.get_output_port_spec("demo", "0.1.0", "out") is None
    assert registry.catalog_json()[0]["outputs"] == {}
    registry._sessions.clear()
    assert registry.catalog_json() == []


async def test_reader_timings_distinguish_queue_and_worker_and_preserve_errors():
    async with aiosqlite.connect(":memory:") as conn:
        await conn.create_function("pause", 0, lambda: time.sleep(0.02))
        instrument_reader(conn)
        blocker = asyncio.create_task(conn._execute(time.sleep, 0.05))
        await asyncio.sleep(0.005)
        metrics = {}
        token = current.set(metrics)
        try:
            with phase("query"):
                async with conn.execute("SELECT pause()") as cursor:
                    assert await cursor.fetchone() == (None,)
            assert metrics["db_ops"] == 3
            assert metrics["db_queue_ms"] >= 10
            assert metrics["db_work_ms"] >= 15
            assert metrics["db_resume_ms"] >= 0
            assert metrics["phases_ms"]["query"] >= 20
            with pytest.raises(aiosqlite.OperationalError):
                await conn.execute("SELECT missing_column")
            assert metrics["db_ops"] == 4
        finally:
            current.reset(token)
            await blocker
        assert current.get() is None
