"""Frozen branch choice and real outer-axis dispatch, without a GPU model."""

import runpy
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from hololab.gateway import execution
from hololab.gateway.app import create_app
from hololab.gateway.handles import Handle
from hololab.gateway.jobs import JobState, JobStateMachine, event_from_transition
from hololab.gateway.registry import NodeSession
from hololab.gateway.workflows import WorkflowGraph, packs_by_key_from_catalog, validate_snapshot
from hololab.manifest import load_manifest
from hololab.manifest.render import rendered_output_paths
from hololab.protocol.messages import GpuInfo, PackInventoryEntry

ROOT = Path(__file__).parents[1]
PACK = ROOT / "community_packs/birefnet-mask@2.2.6"


def graph_for(tags, axes):
    manifest, _ = load_manifest(PACK / "manifest.yaml")
    source = dict(
        name="test/source",
        version="1.0.0",
        inputs={},
        outputs={
            "out": dict(tags=tags, arrayed=True, dim_labels=axes),
        },
    )
    entry = manifest.model_dump(mode="json", by_alias=True)
    graph = WorkflowGraph.model_validate(
        dict(
            nodes=[
                dict(
                    id="src",
                    algorithm_name=source["name"],
                    algorithm_version=source["version"],
                    assigned_node_id="local",
                    position=dict(x=0, y=0),
                ),
                dict(
                    id="dst",
                    algorithm_name=manifest.name,
                    algorithm_version=manifest.version,
                    assigned_node_id="local",
                    position=dict(x=10, y=0),
                    arrayed_toggle=True,
                    params={**{k: v.default for k, v in manifest.params.items()}, "max_frames": 84},
                ),
            ],
            edges=[
                dict(
                    id="wire", source="src", sourceHandle="out", target="dst", targetHandle="video"
                )
            ],
            execution=dict(version=1, packs=[source, entry]),
        )
    )
    return graph, manifest


@pytest.mark.parametrize(
    "tags,axes,expected",
    [
        (["image"], ["cam", "group"], 2),
        (["image"], ["cam", "frame"], 1),
        (["video-source"], ["cam"], 0),
        (["image"], ["cam", ""], "ambiguous"),
        (["image"], ["cam", "wrong"], "no matching"),
        (["image"], ["cam"], "no matching"),
        (["video-source"], ["cam", "frame"], "no matching"),
    ],
)
def test_variant_choice(tags, axes, expected):
    graph, _ = graph_for(tags, axes)
    catalog = graph.execution["packs"]
    packs = packs_by_key_from_catalog(catalog)
    issues = validate_snapshot(
        graph,
        packs_by_key=packs,
        online_node_ids={"local"},
        packs_offered_by_node={"local": set(packs)},
    )

    def call():
        return execution._mapped_union_branch(
            graph,
            catalog,
            graph.nodes[-1],
            "video",
            Handle("src", "local", tags=tags),
        )

    if isinstance(expected, str):
        assert any(i.where == "edge:wire" for i in issues)
        with pytest.raises(execution.WorkflowRunError, match=expected):
            call()
    else:
        assert not issues
        assert call() == expected


def test_dispatch_and_assembly(tmp_path, monkeypatch):
    graph, manifest = graph_for(["image"], ["cam", "group"])
    catalog = graph.execution["packs"]
    # Round-trip the same frozen fields the snapshot store uses.
    graph = WorkflowGraph.model_validate_json(graph.model_dump_json())
    import os

    source = tmp_path / "input"
    source.mkdir()
    actual = os.environ.get("HOLOLAB_TEST_REGROUP_OUTPUT")
    if actual:
        # Neither the test dispatcher nor the real input adapters write here.
        source = Path(actual)
    else:
        pixel = tmp_path / "pixel.png"
        Image.new("RGB", (8, 8)).save(pixel)
        for camera in range(16):
            folder = source / f"p_{camera:016d}"
            folder.mkdir()
            for frame in range(84):
                (folder / f"p_{frame:016d}.png").symlink_to(pixel)
    runtime = runpy.run_path(str(PACK / "run.py"))
    app = create_app(db_path=tmp_path / "isolated.sqlite")
    seen = []

    async def dispatch(**kwargs):
        shard, store = kwargs["shard"], kwargs["store"]
        for state in (JobState.ASSIGNED, JobState.RUNNING):
            updated = JobStateMachine.transition(shard, state)
            kind, payload = event_from_transition(shard, updated)
            await store.update(updated, kind, payload)
            shard = updated
        directory = Path(kwargs["shard_input_paths"]["video"])
        assert runtime["input_kind"](directory) == "array"
        pixels = runtime["array_frames"](directory, max_frames=shard.params["max_frames"])
        assert len(pixels) == 84
        shard_input = await app.state.handles.get(shard.input_handles["video"])
        assert Path(shard_input.path) == directory
        seen.append(directory.name)
        outputs = rendered_output_paths(
            manifest,
            tmp_path,
            "union-test",
            shard.job_id,
            shard_output_prefix=kwargs["shard_output_prefix"],
            shard_element_id=kwargs["shard_element_id"],
        )
        # CPU fixture substitutes alpha-mask generation only.
        masks = Path(outputs["masks"])
        masks.mkdir(parents=True)
        pixel = masks / "p_0000000000000000.png"
        Image.new("L", (8, 8)).save(pixel)
        for index in range(1, len(pixels)):
            (masks / f"p_{index:016d}.png").hardlink_to(pixel)
        done = JobStateMachine.transition(shard, JobState.DONE)
        kind, payload = event_from_transition(shard, done)
        await store.update(done, kind, payload)

    monkeypatch.setattr(execution, "_dispatch_prepared_shard", dispatch)
    with TestClient(app) as client:
        app.state.registry._sessions["local"] = NodeSession(
            node_id="local",
            session_id="isolated",
            node_name="local",
            ws=MagicMock(send_text=AsyncMock()),
            advertised_url=None,
            gpu=GpuInfo(),
            packs=[
                PackInventoryEntry(
                    name=manifest.name, version=manifest.version, manifest_hash="test"
                )
            ],
            protocol_v=1,
            workspace_root=str(tmp_path),
        )
        # The source is intentionally absent from the live catalog.
        app.state.registry.catalog_json = lambda: catalog[1:]

        async def run():
            await app.state.handles.register(
                Handle("source", "local", tags=["image"], path=str(source))
            )
            await app.state.workflows.save_draft(
                workflow_id="union-test", name="isolated", graph=graph
            )
            snap = await app.state.workflows.create_snapshot(workflow_id="union-test", graph=graph)
            jobs = await execution.run_snapshot(
                app,
                workflow_id="union-test",
                snapshot_id=snap.snapshot_id,
                graph=snap.graph,
                skip_graph_nodes={"src"},
                seed_outputs={"src": {"out": "source"}},
            )
            shards = await app.state.jobs_store.list_shards_of(jobs[0])
            assert len(shards) == 16
            assert all(s.state == JobState.DONE for s in shards)
            outputs = await execution._collect_output_handles(app.state.handles, jobs[0])
            handle = await app.state.handles.get(outputs["masks"])
            assert handle.tags == ["image"]
            assert len(list(Path(handle.path).glob("p_*/p_*.png"))) == 16 * 84

        client.portal.call(run)
    assert seen == [f"p_{i:016d}" for i in range(16)]


def test_artifact_cannot_switch_frozen_branch():
    graph, _ = graph_for(["image"], ["cam", "group"])
    with pytest.raises(execution.WorkflowRunError, match="artifact tags contradict"):
        execution._mapped_union_branch(
            graph,
            graph.execution["packs"],
            graph.nodes[-1],
            "video",
            Handle("src", "local", tags=["video-source"]),
        )


def test_selected_image_branch_rejects_empty_and_nested_shards(tmp_path):
    variant = dict(tags=["image"], arrayed=True, dim_labels=["group"])
    with pytest.raises(execution.WorkflowRunError, match="empty outer"):
        execution._validate_mapped_union_paths([], variant, "video")
    with pytest.raises(execution.WorkflowRunError, match="empty invocation"):
        execution._validate_mapped_union_paths([str(tmp_path)], variant, "video")
    (tmp_path / "unexpected_layer").mkdir()
    with pytest.raises(execution.WorkflowRunError, match="expected one image file"):
        execution._validate_mapped_union_paths([str(tmp_path)], variant, "video")
