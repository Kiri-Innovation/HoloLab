"""Numeric wire representations must not invalidate same-release artifacts."""

import hashlib
import json
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from hololab.gateway.app import create_app
from hololab.gateway.canvas_jobs import select_canvas_jobs
from hololab.gateway.handles import Handle
from hololab.gateway.jobs import Job, JobState
from hololab.gateway.parameter_comparison import (
    differing_parameters,
    json_value_equal,
    parameters_equal,
    requests_equal,
    strict_value_equal,
)
from hololab.gateway.preparation import (
    changed_nodes,
    configuration_diff,
    context_revision,
    prepare_execution,
    resolve_recipe,
    semantic_node,
)
from hololab.gateway.workflows import GraphNode, WorkflowGraph


def pair(spec=None, before=10.0, after=10):
    spec = {"type": "float", "default": 10.0} if spec is None else spec
    catalog = [
        {
            "name": "k4d/roma-triangulation-4d",
            "version": "0.1.13",
            "params": {"threshold": spec},
            "inputs": {},
            "outputs": {},
        }
    ]
    old = resolve_recipe(
        WorkflowGraph(
            nodes=[
                GraphNode(
                    id="roma",
                    algorithm_name=catalog[0]["name"],
                    algorithm_version="0.1.13",
                    params={"threshold": before},
                )
            ]
        ),
        catalog,
        parameter_mode="display",
    )
    current = old.model_copy(deep=True)
    current.nodes[0].params["threshold"] = after
    return current, old


def equal(current, old):
    return parameters_equal(
        current, current.nodes[0], old, old.nodes[0], current.nodes[0].params, old.nodes[0].params
    )


@pytest.mark.parametrize(
    ("spec", "before", "after", "expected"),
    [
        ({"type": "float"}, 10.0, 10, True),
        ({"type": "float"}, -0.0, 0, True),
        ({"type": "float"}, 1e20, 100000000000000000000, True),
        ({"type": "float"}, 10.0, 10.1, False),
        ({"type": "float"}, 1.0000000000000002, 1, False),
        ({"type": "float"}, 9007199254740992.0, 9007199254740993, False),
        ({"type": "float"}, 10**400, 10**400 + 1, False),
        ({"type": "float"}, True, 1, False),
        ({"type": "float"}, True, True, False),
        ({"type": "float"}, "10.0", 10, False),
        ({"type": "float"}, "10.0", "10.0", False),
        ({"type": "float"}, float("inf"), float("inf"), False),
        ({"type": "float"}, float("nan"), float("nan"), False),
        ({"type": "float", "min": 1}, 0.0, 0, False),
        ({"type": "int"}, 10.0, 10, False),
        ({"type": "int"}, True, 1, False),
        ({"type": "int"}, 10, 10, True),
        ({"type": "bool"}, True, 1, False),
        ({"type": "string"}, "010", "10", False),
        ({"type": "string", "semantic": "float"}, "10.0", "10", False),
        ({"type": "string"}, "10", 10, False),
        ({"type": "enum", "values": [10, "10"]}, 10.0, 10, False),
        ({"type": "float", "optional": True}, None, None, True),
        ({"type": "float", "optional": True}, None, 0, False),
        ({"type": "array", "items": "float"}, [10.0, 0.5], [10, 0.5], True),
        ({"type": "array", "items": "float"}, [10.0, 1], [1, 10], False),
        ({"type": "array", "items": "float"}, [True], [1], False),
        ({"type": "array", "items": "int"}, [10.0], [10], False),
        ({"type": "array", "items": "string"}, ["010"], ["10"], False),
    ],
)
def test_schema_aware_values(spec, before, after, expected):
    current, old = pair(spec, before, after)
    saved = (current.model_dump_json(), old.model_dump_json())
    assert equal(current, old) is expected
    assert (current.model_dump_json(), old.model_dump_json()) == saved


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ({"a": [10.0]}, {"a": [10]}),
        ([True], [1]),
        (None, 0),
    ],
)
def test_unknown_nested_values_stay_strict(before, after):
    assert not strict_value_equal(before, after)
    assert strict_value_equal({"b": ["010"], "a": 10}, {"a": 10, "b": ["010"]})


def test_missing_null_unknown_keys_and_invalid_schema():
    current, old = pair()
    current.nodes[0].params = {}
    old.nodes[0].params = {"threshold": None}
    assert not equal(current, old)
    # Missing vs explicit default 0.0 is never silently treated as equal.
    current.nodes[0].params = {"threshold": 0.0}
    old.nodes[0].params = {}
    assert not equal(current, old)
    # Nested and unparseable/unknown schemas still get JSON numeric equivalence
    # (10 == 10.0) while preserving bool/string/precision/non-finite distinctions.
    current.nodes[0].params = {"legacy": {"v": 10, "arr": [0, True, "4"]}}
    old.nodes[0].params = {"legacy": {"v": 10.0, "arr": [0.0, True, "4"]}}
    assert equal(current, old)
    current.nodes[0].params = {"legacy": {"v": 10, "arr": [0, 1, "4"]}}
    assert not equal(current, old)
    current.nodes[0].params = {"legacy": {"v": 10, "arr": [0, True, 4]}}
    assert not equal(current, old)
    current, old = pair({"type": "future-number"})
    assert equal(current, old)


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (4.0, 4, True),
        (0.0, 0, True),
        (-0.0, 0, True),
        (1e20, 10**20, True),
        (4.0, 4.1, False),
        (1.0000000000000002, 1, False),
        (9007199254740992.0, 9007199254740993, False),
        (10**400, 10**400 + 1, False),
        (10**400, 1e308, False),
        (float("nan"), float("nan"), False),
        (float("inf"), float("inf"), False),
        (float("-inf"), float("-inf"), False),
        (float("inf"), 10**400, False),
        (True, 1, False),
        (True, 1.0, False),
        (False, 0, False),
        (False, 0.0, False),
        (True, True, True),
        ("4", 4, False),
        ("4.0", 4.0, False),
        ("010", "10", False),
        (None, 0, False),
        (None, 0.0, False),
        (None, False, False),
        (None, None, True),
        (
            {"a": [4.0, 0.0, {"b": -0.0, "flag": True, "s": "4"}]},
            {"a": [4, 0, {"b": 0, "flag": True, "s": "4"}]},
            True,
        ),
        ({"a": [4.0, {"flag": True}]}, {"a": [4, {"flag": 1}]}, False),
        ({"a": [4.0, {"s": "4"}]}, {"a": [4, {"s": 4}]}, False),
        ({"a": [float("nan")]}, {"a": [float("nan")]}, False),
        ({"a": [9007199254740992.0]}, {"a": [9007199254740993]}, False),
        ({"a": 4.0}, {"a": 4, "b": 0}, False),
    ],
)
def test_json_value_equal_matrix(before, after, expected):
    assert json_value_equal(before, after) is expected
    assert json_value_equal(after, before) is expected


@pytest.mark.parametrize("change", ["version", "name"])
def test_different_package_identity_never_matches(change):
    current, old = pair()
    if change == "version":
        old.nodes[0].algorithm_version = "0.1.5"
    else:
        old.nodes[0].algorithm_name = "another/algorithm"
    assert not equal(current, old)
    assert changed_nodes(current, old) == {"roma"}


@pytest.mark.parametrize("change", ["manifest", "code", "missing", "legacy", "schema"])
def test_json_numeric_equivalence_does_not_require_whole_node_spec_match(change):
    current, old = pair()
    if change == "schema":
        old.execution["packs"][0]["params"]["threshold"]["type"] = "int"
    elif change in ("manifest", "code"):
        field = "manifest_hash" if change == "manifest" else "code_sha256"
        current.execution["packs"][0][field] = "new"
        old.execution["packs"][0][field] = "old"
    elif change == "missing":
        old.execution = None
    elif change == "legacy":
        old.execution["legacy"] = True
    assert equal(current, old)
    assert configuration_diff(current, old) == []
    assert changed_nodes(current, old) == set()
    # Real changes, bool/int mismatches, and string mismatches still surface.
    current.nodes[0].params["threshold"] = 10.1
    assert not equal(current, old)
    current.nodes[0].params["threshold"] = True
    old.nodes[0].params["threshold"] = 1
    assert not equal(current, old)
    current.nodes[0].params["threshold"] = "10"
    old.nodes[0].params["threshold"] = 10
    assert not equal(current, old)


@pytest.mark.parametrize("source", ["interface", "code"])
def test_missing_catalog_uses_only_recorded_node_declaration(source):
    # Int64 decimal-text decoding is schema-only (str vs int), so it requires an
    # authentic recorded declaration rather than borrowing a legacy backfill.
    big = 9007199254740993
    current, old = pair({"type": "int"}, before=big, after=str(big))
    pack = deepcopy(old.execution["packs"][0])
    old.execution = {"legacy": True, "packs": [pack]}
    if source == "interface":
        raw = json.dumps({**pack, "arrayable": False})
        old.nodes[0].interface_snapshot = {
            "schemaVersion": 1,
            "declaration_json": raw,
            "sha256": hashlib.sha256(raw.encode()).hexdigest(),
        }
    else:
        old.nodes[0].code_identity = {"sha256": "frozen", "manifest": {"normalized": pack}}
    assert equal(current, old)
    if source == "interface":
        old.nodes[0].interface_snapshot["sha256"] = "invalid"
    else:
        old.nodes[0].code_identity["manifest"]["normalized"]["version"] = "0.1.5"
    assert not equal(current, old)


def test_all_comparison_consumers_share_numeric_semantics():
    current, old = pair()
    previous_bytes = old.model_dump_json()
    assert configuration_diff(current, old) == []
    assert changed_nodes(current, old) == set()
    assert requests_equal(
        current,
        current.nodes[0],
        old,
        old.nodes[0],
        semantic_node(current.nodes[0]),
        semantic_node(old.nodes[0]),
    )
    job = dict(
        job_id="job",
        graph_node_id="roma",
        algorithm_name=old.nodes[0].algorithm_name,
        algorithm_version="0.1.13",
        state="done",
        params={"threshold": 10.0},
    )
    assert select_canvas_jobs(current, [("s", job)], {"s": (old, [job])})[0]["job_id"] == "job"
    assert old.model_dump_json() == previous_bytes
    # Revisions/CAS are deliberately not redefined as semantic equality.
    assert context_revision(current, old.execution["packs"]) != context_revision(
        old, old.execution["packs"]
    )
    job["algorithm_version"] = "0.1.5"
    assert select_canvas_jobs(current, [("s", job)], {"s": (old, [job])}) == []
    without_params = {key: value for key, value in job.items() if key != "params"}
    assert (
        select_canvas_jobs(current, [("s", without_params)], {"s": (old, [without_params])}) == []
    )
    current.nodes[0].params["threshold"] = 10.1
    assert changed_nodes(current, old) == {"roma"}
    assert len(configuration_diff(current, old)) == 1
    assert select_canvas_jobs(current, [("s", job)], {"s": (old, [job])}) == []


def test_requested_values_keep_non_parameter_types_and_missing_history():
    current, old = pair()
    left, right = semantic_node(current.nodes[0]), semantic_node(old.nodes[0])
    assert not requests_equal(current, current.nodes[0], old, old.nodes[0], left, None)
    right["parallelism"] = True
    assert not requests_equal(current, current.nodes[0], old, old.nodes[0], left, right)


@pytest.fixture
def api(tmp_path, monkeypatch):
    from tests.test_frozen_execution import setup

    monkeypatch.setenv("HOLOLAB_HOME", str(tmp_path / "home"))
    with TestClient(create_app(db_path=tmp_path / "test.sqlite")) as client:
        _app, catalog, graph, received = setup(client, tmp_path)
        catalog[0]["params"] = {"count": {"type": "float", "default": 10.0}}
        graph.nodes[0].params = {"count": 10.0}
        yield client, catalog, graph, received


def seed(client, graph, state, legacy=False):
    async def create():
        app = client.app
        row = await app.state.workflows.save_draft(workflow_id=None, name="numeric", graph=graph)
        frozen = await prepare_execution(app, row.graph)
        if legacy:
            frozen.execution = None
        snap = await app.state.workflows.create_snapshot(workflow_id=row.workflow_id, graph=frozen)
        node = frozen.nodes[0]
        await app.state.jobs_store.create(
            Job(
                job_id="recorded",
                snapshot_id=snap.snapshot_id,
                workflow_id=row.workflow_id,
                graph_node_id=node.id,
                node_id="node",
                algorithm_name=node.algorithm_name,
                algorithm_version=node.algorithm_version,
                params=dict(node.params),
                input_handles={},
                state=state,
            )
        )
        await app.state.snapshot_jobs.attribute(snap.snapshot_id, "recorded", node.id)
        if state is JobState.DONE:
            await app.state.handles.register(
                Handle(
                    handle_id="output",
                    node_id="node",
                    storage="file",
                    tags=["text"],
                    path="/isolated/output",
                    job_id="recorded",
                    output_port_name="out",
                )
            )
        return row.workflow_id, snap.snapshot_id

    return client.portal.call(create)


@pytest.mark.parametrize("state", [JobState.DONE, JobState.RUNNING, JobState.PENDING])
def test_analyze_endpoint_browser_roundtrip_and_state(api, state):
    client, _catalog, graph, _ = api
    wid, sid = seed(client, graph, state)
    # JSON.stringify(JSON.parse(...)) emits 10, not Python's 10.0.
    browser_graph = graph.model_dump(mode="json")
    browser_graph["nodes"][0]["params"]["count"] = 10
    response = client.post(f"/api/workflows/{wid}/analyze", json={"graph": browser_graph})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["diff"] == []
    assert result["staleness"]["a"] is None
    assert result["canvas_jobs"][0]["state"] == state.value
    assert result["canvas_jobs"][0]["job_id"] == "recorded"
    assert (
        client.get(f"/api/snapshots/{sid}").json()["graph"]["nodes"][0]["params"]["count"] == 10.0
    )
    browser_graph["nodes"][0]["params"]["count"] = 10.1
    changed = client.post(f"/api/workflows/{wid}/analyze", json={"graph": browser_graph}).json()
    assert changed["diff"]
    assert changed["staleness"]["a"] is not None
    assert changed["canvas_jobs"] == []


@pytest.mark.parametrize(
    ("state", "legacy", "expected"),
    [
        (JobState.FAILED, False, "continue"),
        (JobState.DONE, False, "fork"),
        (JobState.FAILED, True, "continue"),
    ],
)
def test_dispatch_endpoint_float_representation(api, state, legacy, expected):
    client, _, graph, received = api
    wid, sid = seed(client, graph, state, legacy=legacy)
    graph.nodes[0].params["count"] = 10
    client.portal.call(
        lambda: client.app.state.workflows.save_draft(workflow_id=wid, name="numeric", graph=graph)
    )
    response = client.post(f"/api/workflows/{wid}/dispatch/a")
    assert response.status_code == 200, response.text
    assert response.json()["operation"] == expected
    assert (response.json()["snapshot_id"] == sid) is (expected == "continue")
    assert received  # Fake node callback only: no process/GPU work.


def test_legacy_endpoint_preserves_json_numbers_without_borrowing_schema(api):
    client, catalog, graph, _ = api
    wid, _ = seed(client, graph, JobState.DONE, legacy=True)
    # 10.0 vs 10 is basic JSON numeric equivalence even on a legacy snapshot.
    browser_graph = graph.model_dump(mode="json")
    browser_graph["nodes"][0]["params"]["count"] = 10
    response = client.post(f"/api/workflows/{wid}/analyze", json={"graph": browser_graph})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["diff"] == []
    assert result["canvas_jobs"][0]["job_id"] == "recorded"

    # A type mismatch (string vs number) is never relaxed by borrowing current schema.
    browser_graph["nodes"][0]["params"]["count"] = "10"
    mismatch = client.post(f"/api/workflows/{wid}/analyze", json={"graph": browser_graph}).json()
    assert mismatch["diff"]
    assert mismatch["canvas_jobs"] == []

    # A newly added manifest parameter (default 0.0) absent from legacy history stays dirty.
    catalog[0]["params"]["ground_rot_x_deg"] = {"type": "float", "default": 0.0}
    browser_graph["nodes"][0]["params"]["count"] = 10
    added = client.post(f"/api/workflows/{wid}/analyze", json={"graph": browser_graph}).json()
    assert any("ground_rot_x_deg: (未设置) → 0.0" in d["description"] for d in added["diff"])
    assert added["canvas_jobs"] == []


@pytest.mark.parametrize("change", ["draft", "head", "bytes"])
def test_comparison_fix_does_not_relax_snapshot_cas(api, change):
    from fastapi import HTTPException

    client, _, graph, _ = api
    wid, sid = seed(client, graph, JobState.FAILED)

    async def exercise():
        app = client.app
        baseline = await app.state.workflows.get_snapshot(sid)
        prepared = baseline.graph.model_copy(deep=True)
        prepared.nodes[0].params["count"] = 10
        prepared.execution["draft_updated_ts"] = (
            await app.state.workflows.get_draft(wid)
        ).updated_ts
        if change == "draft":
            await app.state.workflows.save_draft(workflow_id=wid, name="edited", graph=graph)
        elif change == "head":
            await app.state.workflows.create_snapshot(workflow_id=wid, graph=baseline.graph)
        else:

            async def reformat(conn):
                raw = json.dumps(json.loads(baseline.graph.model_dump_json()), indent=2)
                await conn.execute(
                    "UPDATE snapshots SET graph_json=? WHERE snapshot_id=?", (raw, sid)
                )

            await app.state.db.write(reformat)
        with pytest.raises(HTTPException) as error:
            await app.state.workflows.extend_snapshot(baseline, prepared, protected={"a"})
        assert error.value.status_code == 409
        if change == "bytes":
            assert error.value.detail == "Run evidence changed before Continue commit"
        if change == "draft":
            with pytest.raises(HTTPException) as create_error:
                await app.state.workflows.create_snapshot(workflow_id=wid, graph=prepared)
            assert create_error.value.status_code == 409

    client.portal.call(exercise)


def test_sparse_recorded_manifest_and_expanded_catalog_share_schema():
    from hololab.manifest.schema import ParamSpec

    big = 9007199254740993
    current, old = pair({"type": "int"}, before=big, after=str(big))
    raw = deepcopy(old.execution["packs"][0])
    old.execution = {"legacy": True, "packs": []}
    old.nodes[0].code_identity = {"sha256": "frozen", "manifest": {"normalized": raw}}
    current.execution["packs"][0]["params"]["threshold"] = ParamSpec.model_validate(
        raw["params"]["threshold"]
    ).model_dump(mode="json")
    assert equal(current, old)
    current.execution["packs"][0]["params"]["threshold"]["future_semantics"] = "different"
    assert not equal(current, old)


@pytest.mark.parametrize("manifest", [None, {}, {"normalized": None}])
def test_incomplete_historical_metadata_fails_closed(manifest):
    big = 9007199254740993
    current, old = pair({"type": "int"}, before=big, after=str(big))
    old.execution = {"packs": [None]}
    old.nodes[0].code_identity = {"sha256": "old", "manifest": manifest}
    assert not equal(current, old)
    assert not parameters_equal(current, current.nodes[0], old, old.nodes[0], None, {})


@pytest.mark.parametrize("conflicting", [False, True])
def test_batch_preserves_duplicate_catalog_evidence(conflicting):
    from hololab.gateway.parameter_comparison import parameter_comparison_batch

    big = 9007199254740993
    current, old = pair({"type": "int"}, before=big, after=str(big))
    duplicate = deepcopy(old.execution["packs"][0])
    if conflicting:
        duplicate["params"]["threshold"]["type"] = "string"
    old.execution["packs"].append(duplicate)
    assert equal(current, old) is not conflicting
    with parameter_comparison_batch():
        assert equal(current, old) is not conflicting
        assert equal(current, old) is not conflicting
    # A later operation must read the current evidence.
    old.execution["packs"].pop()
    with parameter_comparison_batch():
        assert equal(current, old)


def test_real_f81c2aa5_pi4_manifest_and_code_drift_regression():
    """Reproduce the Kiri4090 f81c2aa5 bug: two pi4-segment-track nodes,
    newly added ground_rot_* defaults, removed legacy vel_max_speed_mps, and
    drifted code_sha256 across tracker/stitch/window packs."""
    from hololab.gateway.case_fork_sync import invalidated_nodes_between_states

    old_track_pack = {
        "name": "k4d/pi4-segment-track",
        "version": "0.7.0+",
        "manifest_hash": "7982713bc80b",
        "code_sha256": "acc71e66da2f",
        "params": {
            "dedup_pixel_radius": {"type": "float", "default": 4.0},
            "min_geo_confidence": {"type": "float", "default": 0.0},
            "merge_fill_gaps": {"type": "bool", "default": True},
            "max_queries": {"type": "int", "default": 0},
        },
        "inputs": {},
        "outputs": {},
    }
    new_track_pack = deepcopy(old_track_pack)
    new_track_pack["manifest_hash"] = "4eef805c8832"
    new_track_pack["code_sha256"] = "ecb7ce6d83d9"
    new_track_pack["params"]["ground_rot_x_deg"] = {"type": "float", "default": 0.0}
    new_track_pack["params"]["ground_rot_z_deg"] = {"type": "float", "default": 0.0}

    old_stitch_pack = {
        "name": "k4d/pi4-segment-stitch",
        "version": "0.7.0+",
        "manifest_hash": "c699ef86b3cd",
        "code_sha256": "b31cc15400d0",
        "params": {
            "align_max_scale": {"type": "float", "default": 5.0},
            "stitch_pixel_radius": {"type": "float", "default": 4.0},
        },
        "inputs": {},
        "outputs": {},
    }
    new_stitch_pack = {**deepcopy(old_stitch_pack), "code_sha256": "eb013d59751a"}

    # Node 1 stores ints (like 86c1af8b); Node 2 stores floats + removed legacy
    # vel_max_speed_mps=0.0 (like pi4_segment_track); Node 3 is downstream stitch.
    raw_graph = WorkflowGraph(
        nodes=[
            GraphNode(
                id="86c1af8b",
                algorithm_name="k4d/pi4-segment-track",
                algorithm_version="0.7.0+",
                params={
                    "dedup_pixel_radius": 4,
                    "min_geo_confidence": 0,
                    "vel_max_speed_mps": 0,
                    "merge_fill_gaps": True,
                    "max_queries": 0,
                },
            ),
            GraphNode(
                id="pi4_segment_track",
                algorithm_name="k4d/pi4-segment-track",
                algorithm_version="0.7.0+",
                params={
                    "dedup_pixel_radius": 4.0,
                    "min_geo_confidence": 0.0,
                    "vel_max_speed_mps": 0.0,
                    "merge_fill_gaps": True,
                    "max_queries": 8,
                },
            ),
            GraphNode(
                id="pi4_segment_stitch",
                algorithm_name="k4d/pi4-segment-stitch",
                algorithm_version="0.7.0+",
                params={
                    "align_max_scale": 5.0,
                    "stitch_pixel_radius": 4.0,
                    "vel_max_speed_mps": 0.0,
                },
            ),
        ],
        edges=[
            {
                "id": "e1",
                "source": "pi4_segment_track",
                "sourceHandle": "tracked_segment",
                "target": "pi4_segment_stitch",
                "targetHandle": "segments",
            }
        ],
    )
    old_snap = resolve_recipe(raw_graph, [old_track_pack, old_stitch_pack], parameter_mode="run")

    # Simulate browser JS roundtrip: 4.0 -> 4, 0.0 -> 0, 5.0 -> 5.
    js_draft = raw_graph.model_copy(deep=True)
    js_draft.nodes[1].params.update(
        {"dedup_pixel_radius": 4, "min_geo_confidence": 0, "vel_max_speed_mps": 0}
    )
    js_draft.nodes[2].params.update(
        {"align_max_scale": 5, "stitch_pixel_radius": 4, "vel_max_speed_mps": 0}
    )

    # 1. Against old 22-param snapshot: ONLY the 4 newly added ground_rot_* diffs appear!
    # Zero false 4.0->4, 0.0->0, 5.0->5 on track or stitch.
    current = resolve_recipe(js_draft, [new_track_pack, new_stitch_pack], parameter_mode="display")
    diffs = [d["description"] for d in configuration_diff(current, old_snap)]
    assert diffs == [
        "节点 k4d/pi4-segment-track 参数 ground_rot_x_deg: (未设置) → 0.0",
        "节点 k4d/pi4-segment-track 参数 ground_rot_z_deg: (未设置) → 0.0",
        "节点 k4d/pi4-segment-track 参数 ground_rot_x_deg: (未设置) → 0.0",
        "节点 k4d/pi4-segment-track 参数 ground_rot_z_deg: (未设置) → 0.0",
    ]
    assert changed_nodes(current, old_snap) == {"86c1af8b", "pi4_segment_track"}
    # Newly added params invalidate canvas job reuse for pi4_segment_track.
    track_job = {
        "job_id": "old-track-job",
        "graph_node_id": "pi4_segment_track",
        "algorithm_name": "k4d/pi4-segment-track",
        "algorithm_version": "0.7.0+",
        "state": "done",
        "params": dict(old_snap.nodes[1].params),
    }
    assert select_canvas_jobs(current, [("s", track_job)], {"s": (old_snap, [track_job])}) == []

    # 2. Against a 24-param snapshot when ONLY code_sha256 drifted (e.g. tracker.py edited):
    # configuration_diff has ZERO spurious parameter diffs, including removed vel_max_speed_mps.
    new_snap = resolve_recipe(
        raw_graph,
        [
            {**deepcopy(new_track_pack), "code_sha256": "d606c8dd5597"},
            new_stitch_pack,
        ],
        parameter_mode="run",
    )
    assert configuration_diff(current, new_snap) == []
    assert (
        differing_parameters(
            current,
            current.nodes[1],
            new_snap,
            new_snap.nodes[1],
            current.nodes[1].params,
            new_snap.nodes[1].params,
        )
        == set()
    )

    # 3. Real code-identity cache invalidation is NOT hidden!
    new_snap_with_code = new_snap.model_copy(deep=True)
    new_snap_with_code.nodes[1].code_identity = {"sha256": "d606c8dd5597"}
    new_snap_with_code.nodes[2].code_identity = {"sha256": "eb013d59751a"}
    current_with_code = current.model_copy(deep=True)
    current_with_code.nodes[1].code_identity = {"sha256": "ecb7ce6d83d9"}
    current_with_code.nodes[2].code_identity = {"sha256": "eb013d59751a"}
    assert invalidated_nodes_between_states(current_with_code, {}, new_snap_with_code, {}) == {
        "pi4_segment_track",
        "pi4_segment_stitch",
    }
    assert context_revision(js_draft, [new_track_pack, new_stitch_pack]) != context_revision(
        js_draft, [{**deepcopy(new_track_pack), "code_sha256": "d606c8dd5597"}, new_stitch_pack]
    )

    # 4. Real value or type changes on removed/declared params still show up.
    js_draft.nodes[1].params["vel_max_speed_mps"] = 0.5
    changed_vel = resolve_recipe(
        js_draft, [new_track_pack, new_stitch_pack], parameter_mode="display"
    )
    assert [d["description"] for d in configuration_diff(changed_vel, new_snap)] == [
        "节点 k4d/pi4-segment-track 参数 vel_max_speed_mps: 0.0 → 0.5"
    ]
    js_draft.nodes[1].params["vel_max_speed_mps"] = 0
    js_draft.nodes[1].params["merge_fill_gaps"] = 1  # int instead of bool True
    changed_bool = resolve_recipe(
        js_draft, [new_track_pack, new_stitch_pack], parameter_mode="display"
    )
    assert [d["description"] for d in configuration_diff(changed_bool, new_snap)] == [
        "节点 k4d/pi4-segment-track 参数 merge_fill_gaps: true → 1"
    ]
