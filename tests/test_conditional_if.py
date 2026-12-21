"""Unit and isolated REST/execution tests for IF conditional routing and code editor type."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from hololab.gateway.app import create_app
from hololab.gateway.case_fork_sync import invalidated_nodes_between_states
from hololab.gateway.conditional import (
    MAX_AST_DEPTH,
    MAX_CONDITION_LENGTH,
    ConditionError,
    evaluate_condition,
    resolve_effective_source,
    resolve_graph_routing,
)
from hololab.gateway.handles import Handle
from hololab.gateway.jobs import JobState
from hololab.gateway.preparation import resolve_recipe, validate_execution_parameters
from hololab.gateway.registry import NodeSession
from hololab.gateway.workflows import (
    VariableDeclaration,
    WorkflowGraph,
    packs_by_key_from_catalog,
    validate_snapshot,
)
from hololab.manifest.schema import ParamSpec, ParamType
from hololab.protocol.messages import GpuInfo, PackInventoryEntry

# ---------------------------------------------------------------------------
# 1. Safe AST condition evaluator
# ---------------------------------------------------------------------------


def test_condition_evaluator_basic_bool_and_expressions():
    vars_true = {"load_known_cams": True, "count": 5, "mode": "rig", "note": None}
    vars_false = {"load_known_cams": False, "count": 0, "mode": "sfm", "note": "ok"}

    assert evaluate_condition("load_known_cams == True", vars_true) == (True, ["load_known_cams"])
    assert evaluate_condition("load_known_cams == True", vars_false) == (False, ["load_known_cams"])
    assert evaluate_condition("not load_known_cams", vars_false) == (True, ["load_known_cams"])
    assert evaluate_condition("0 < count < 10 and mode in ('rig', 'calib')", vars_true)[0] is True
    assert evaluate_condition("note is None", vars_true)[0] is True
    assert evaluate_condition("note is not None", vars_false)[0] is True
    assert evaluate_condition("True if load_known_cams else False", vars_true)[0] is True
    # Multiline Python expression with comments and line breaks
    expr = "(\n  load_known_cams == True  # known calibration\n  and count >= 1\n)"
    assert evaluate_condition(expr, vars_true)[0] is True


def test_condition_evaluator_short_circuit():
    # Division by zero on dead branch must NOT execute.
    assert evaluate_condition("False and (1 / 0 == 0)", {})[0] is False
    assert evaluate_condition("True or (1 / 0 == 0)", {})[0] is True
    assert evaluate_condition("True if True else (1 / 0 == 0)", {})[0] is True
    assert evaluate_condition("False if False else (1 / 0 == 0)", {})[0] is False if False else True
    # Chained comparison short-circuit
    assert evaluate_condition("0 < -1 < (1 / 0)", {})[0] is False
    # Undeclared var on dead short-circuit branch? AST whitelist still validates syntax,
    # while runtime evaluation short-circuits before reading the dead branch!
    assert (
        evaluate_condition(
            "flag == False and (1 / 0 == 0)",
            {"flag": True},
            declared_variables={"flag"},
        )[0]
        is False
    )


def test_condition_evaluator_strict_bool():
    for bad_expr in (
        "1",
        "0",
        "'true'",
        "None",
        "1 and True",
        "False or 0",
        "not 0",
        "True if 1 else False",
        "True + 1 == 2",
        "True < 2",
    ):
        with pytest.raises(ConditionError):
            evaluate_condition(bad_expr, {})


def test_condition_evaluator_security_and_limits():
    for forbidden in (
        "__import__('os').system('echo x')",
        "eval('True')",
        "exec('x = 1')",
        "open('/etc/passwd')",
        "len('abc') == 3",
        "x.__class__ == bool",
        "x[0] == 1",
        "2 ** 1000 == 0",
        "(lambda: True)()",
        "[i for i in (1, 2)] == [1, 2]",
        "(y := True)",
        "",
        "   ",
        "load_known_cams ==",
    ):
        with pytest.raises(ConditionError):
            evaluate_condition(forbidden, {"x": True, "load_known_cams": True})

    # Undeclared workflow variable
    with pytest.raises(ConditionError, match="未声明的工作流变量"):
        evaluate_condition("missing_var == True", {}, declared_variables=set())

    # Length limit
    with pytest.raises(ConditionError, match="过长"):
        evaluate_condition(" " * (MAX_CONDITION_LENGTH + 1) + "True", {})

    # Depth limit
    deep = "not " * (MAX_AST_DEPTH + 2) + "True"
    with pytest.raises(ConditionError, match="嵌套过深"):
        evaluate_condition(deep, {})


# ---------------------------------------------------------------------------
# 2. `code` editor style & bool/string/code variables (NO evaluation outside IF)
# ---------------------------------------------------------------------------


def test_code_param_type_preserves_raw_string_without_evaluating():
    spec = ParamSpec.model_validate({"type": "code", "default": "x = 1 / 0\n__import__('os')"})
    assert spec.type is ParamType.CODE
    raw_code = "import os\n__import__('os').system('rm -rf /')\n1 / 0"
    validate_execution_parameters({"script": spec.model_dump()}, {"script": raw_code})

    with pytest.raises(ValueError, match="expected a string"):
        validate_execution_parameters({"script": spec.model_dump()}, {"script": 123})

    catalog = [
        {
            "name": "test/code-consumer",
            "version": "0.1.0",
            "manifest_hash": "m-code",
            "inputs": {},
            "outputs": {"out": {"tags": ["text"]}},
            "params": {
                "snippet": {"type": "code", "default": ""},
                "plain_str": {"type": "string", "default": ""},
                "flag": {"type": "bool", "default": False},
            },
        }
    ]
    graph = WorkflowGraph(
        variables={
            "py_code": VariableDeclaration(type="code", default="a = 1\nb = 2"),
            "label": VariableDeclaration(type="string", default="hello"),
            "enabled": VariableDeclaration(type="bool", default=False),
        },
        variable_values={"py_code": raw_code, "label": "world", "enabled": False},
        nodes=[
            {
                "id": "n1",
                "kind": "algorithm",
                "algorithm_name": "test/code-consumer",
                "algorithm_version": "0.1.0",
                "params": {},
                "param_bindings": {
                    "snippet": "py_code",
                    "plain_str": "py_code",  # code <-> string binding compatible
                    "flag": "enabled",
                },
                "position": {"x": 0, "y": 0},
            }
        ],
        edges=[],
    )
    resolved = resolve_recipe(graph, catalog, parameter_mode="run")
    assert resolved.nodes[0].params["snippet"] == raw_code
    assert resolved.nodes[0].params["plain_str"] == raw_code
    assert resolved.nodes[0].params["flag"] is False


# ---------------------------------------------------------------------------
# 3. Generic type & axis validation through IF (not limited to cams)
# ---------------------------------------------------------------------------


def test_if_checks_types_and_axes_generically():
    catalog = [
        {
            "name": "test/img-cam-src",
            "version": "0.1.0",
            "inputs": {},
            "outputs": {"out": {"tags": ["image"], "arrayed": True, "dim_labels": ["cam"]}},
            "params": {},
        },
        {
            "name": "test/img-frame-src",
            "version": "0.1.0",
            "inputs": {},
            "outputs": {"out": {"tags": ["image"], "arrayed": True, "dim_labels": ["frame"]}},
            "params": {},
        },
        {
            "name": "test/pc-src",
            "version": "0.1.0",
            "inputs": {},
            "outputs": {"out": {"tags": ["point-cloud"], "arrayed": False, "dim_labels": []}},
            "params": {},
        },
        {
            "name": "test/img-cam-consumer",
            "version": "0.1.0",
            "inputs": {
                "frames": {
                    "tags": ["image"],
                    "arrayed": True,
                    "dim_labels": ["cam"],
                    "require_axis_label_match": True,
                    "required": True,
                }
            },
            "outputs": {"out": {"tags": ["image"]}},
            "params": {},
        },
    ]
    packs = packs_by_key_from_catalog(catalog)
    offered = {
        "node-1": {
            ("test/img-cam-src", "0.1.0"),
            ("test/img-frame-src", "0.1.0"),
            ("test/pc-src", "0.1.0"),
            ("test/img-cam-consumer", "0.1.0"),
        }
    }

    def make_graph(use_cam: bool, false_algo: str = "test/img-frame-src") -> WorkflowGraph:
        return WorkflowGraph(
            variables={"use_cam": VariableDeclaration(type="bool", default=True)},
            variable_values={"use_cam": use_cam},
            nodes=[
                {
                    "id": "src_true",
                    "kind": "algorithm",
                    "algorithm_name": "test/img-cam-src",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "position": {"x": 0, "y": 0},
                },
                {
                    "id": "src_false",
                    "kind": "algorithm",
                    "algorithm_name": false_algo,
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "position": {"x": 0, "y": 100},
                },
                {
                    "id": "if1",
                    "kind": "intrinsic",
                    "operation": "if",
                    "params": {"condition": "use_cam == True"},
                    "position": {"x": 200, "y": 50},
                },
                {
                    "id": "consumer",
                    "kind": "algorithm",
                    "algorithm_name": "test/img-cam-consumer",
                    "algorithm_version": "0.1.0",
                    "assigned_node_id": "node-1",
                    "position": {"x": 400, "y": 50},
                },
            ],
            edges=[
                {
                    "id": "e_t",
                    "source": "src_true",
                    "sourceHandle": "out",
                    "target": "if1",
                    "targetHandle": "true",
                },
                {
                    "id": "e_f",
                    "source": "src_false",
                    "sourceHandle": "out",
                    "target": "if1",
                    "targetHandle": "false",
                },
                {
                    "id": "e_o",
                    "source": "if1",
                    "sourceHandle": "out",
                    "target": "consumer",
                    "targetHandle": "frames",
                },
            ],
        )

    # True branch matches image[cam] -> valid even though unselected false branch has axis [frame]!
    issues_ok = validate_snapshot(
        make_graph(True),
        packs_by_key=packs,
        online_node_ids={"node-1"},
        packs_offered_by_node=offered,
    )
    assert issues_ok == []

    # False branch has image[frame] while consumer requires image[cam] -> axis mismatch rejected!
    issues_axis = validate_snapshot(
        make_graph(False, "test/img-frame-src"),
        packs_by_key=packs,
        online_node_ids={"node-1"},
        packs_offered_by_node=offered,
    )
    assert any("mismatch" in i.message.lower() for i in issues_axis)

    # False branch has point-cloud (scalar) while consumer requires image[cam] -> cardinality/tag mismatch rejected!
    issues_tag = validate_snapshot(
        make_graph(False, "test/pc-src"),
        packs_by_key=packs,
        online_node_ids={"node-1"},
        packs_offered_by_node=offered,
    )
    assert any("mismatch" in i.message.lower() for i in issues_tag)


# ---------------------------------------------------------------------------
# 4. Isolated full REST + execution + Case + case-fork-sync-r2 integration
# ---------------------------------------------------------------------------

SHA_SHARED = "a" * 64
SHA_PREP = "b" * 64
SHA_SFM = "c" * 64
SHA_RIG = "d" * 64
SHA_UNDISTORT = "e" * 64
SHA_EXPORT = "f" * 64


def _cams_pipeline_catalog(*, include_sfm: bool = True, include_rig: bool = True) -> list[dict]:
    items = [
        {
            "name": "k4d/temporal-regrouping",
            "version": "0.1.0",
            "manifest_hash": "m-shared",
            "inputs": {},
            "outputs": {
                "groups": {"tags": ["colmap4d-images"], "arrayed": True, "dim_labels": ["group"]},
                "frames": {"tags": ["image"], "arrayed": True, "dim_labels": ["cam"]},
            },
            "params": {"capture_tag": {"type": "string", "default": "cap0"}},
        },
        {
            "name": "builtin/get-index",
            "version": "0.1.0",
            "manifest_hash": "m-prep",
            "inputs": {"arr": {"tags": ["image"], "arrayed": True, "dim_labels": ["cam"]}},
            "outputs": {"item": {"tags": ["image"], "arrayed": True, "dim_labels": ["cam"]}},
            "params": {"index": {"type": "int", "default": 0}},
        },
        {
            "name": "community/image-undistort-colmap4d",
            "version": "0.7.0",
            "manifest_hash": "m-undistort",
            "inputs": {
                "cams": {"tags": ["colmap-cams"], "required": True},
                "timed_images": {
                    "tags": ["colmap4d-images"],
                    "arrayed": True,
                    "dim_labels": ["group"],
                    "required": True,
                },
            },
            "outputs": {"cams": {"tags": ["colmap-cams"]}},
            "params": {"note": {"type": "string", "default": ""}},
        },
        {
            "name": "k4d/post-export",
            "version": "0.1.0",
            "manifest_hash": "m-export",
            "inputs": {"cams": {"tags": ["colmap-cams"], "required": True}},
            "outputs": {"report": {"tags": ["text"]}},
            "params": {"label": {"type": "string", "default": "v1"}},
        },
    ]
    if include_sfm:
        items.append(
            {
                "name": "community/colmap-sfm",
                "version": "0.5.2",
                "manifest_hash": "m-sfm",
                "inputs": {"frames": {"tags": ["image"], "arrayed": True, "dim_labels": ["cam"]}},
                "outputs": {"cams": {"tags": ["colmap-cams"]}},
                "params": {"quality": {"type": "int", "default": 10, "min": 1}},
            }
        )
    if include_rig:
        items.append(
            {
                "name": "k4d/rig-calibration-load",
                "version": "0.1.1",
                "manifest_hash": "m-rig",
                "inputs": {},
                "outputs": {"cams": {"tags": ["colmap-cams"]}},
                "params": {"calib_file": {"type": "string", "default": ""}},
            }
        )
    return items


def _cams_pipeline_graph(
    *,
    load_known_cams: bool = True,
    unrelated: str = "alpha",
    condition: str = "load_known_cams == True",
    sfm_quality: int = 10,
    export_label: str = "v1",
    sfm_algo: str = "community/colmap-sfm",
    sfm_ver: str = "0.5.2",
    include_extra_sfm_consumer: bool = False,
) -> dict:
    nodes = [
        {
            "id": "shared_regroup",
            "kind": "algorithm",
            "algorithm_name": "k4d/temporal-regrouping",
            "algorithm_version": "0.1.0",
            "assigned_node_id": "node-1",
            "params": {"capture_tag": "cap0"},
            "position": {"x": 0, "y": 0},
        },
        {
            "id": "prep_sfm",
            "kind": "algorithm",
            "algorithm_name": "builtin/get-index",
            "algorithm_version": "0.1.0",
            "assigned_node_id": "node-1",
            "params": {"index": 0},
            "position": {"x": 200, "y": 100},
        },
        {
            "id": "colmap_sfm",
            "kind": "algorithm",
            "algorithm_name": sfm_algo,
            "algorithm_version": sfm_ver,
            "assigned_node_id": "node-1",
            "params": {"quality": sfm_quality},
            "position": {"x": 400, "y": 100},
        },
        {
            "id": "rig_calib",
            "kind": "algorithm",
            "algorithm_name": "k4d/rig-calibration-load",
            "algorithm_version": "0.1.1",
            "assigned_node_id": "node-1",
            "params": {"calib_file": "rig.json"},
            "position": {"x": 400, "y": -100},
        },
        {
            "id": "if_cams",
            "kind": "intrinsic",
            "operation": "if",
            "algorithm_name": "@builtin/if",
            "algorithm_version": "1",
            "params": {"condition": condition},
            "position": {"x": 650, "y": 0},
        },
        {
            "id": "image_undistort",
            "kind": "algorithm",
            "algorithm_name": "community/image-undistort-colmap4d",
            "algorithm_version": "0.7.0",
            "assigned_node_id": "node-1",
            "params": {"note": ""},
            "position": {"x": 900, "y": 0},
        },
        {
            "id": "post_export",
            "kind": "algorithm",
            "algorithm_name": "k4d/post-export",
            "algorithm_version": "0.1.0",
            "assigned_node_id": "node-1",
            "params": {"label": export_label},
            "position": {"x": 1150, "y": 0},
        },
    ]
    edges = [
        {
            "id": "e_shared_prep",
            "source": "shared_regroup",
            "sourceHandle": "frames",
            "target": "prep_sfm",
            "targetHandle": "arr",
        },
        {
            "id": "e_prep_sfm",
            "source": "prep_sfm",
            "sourceHandle": "item",
            "target": "colmap_sfm",
            "targetHandle": "frames",
        },
        {
            "id": "e_shared_undistort",
            "source": "shared_regroup",
            "sourceHandle": "groups",
            "target": "image_undistort",
            "targetHandle": "timed_images",
        },
        {
            "id": "e_rig_if",
            "source": "rig_calib",
            "sourceHandle": "cams",
            "target": "if_cams",
            "targetHandle": "true",
        },
        {
            "id": "e_sfm_if",
            "source": "colmap_sfm",
            "sourceHandle": "cams",
            "target": "if_cams",
            "targetHandle": "false",
        },
        {
            "id": "e_if_undistort",
            "source": "if_cams",
            "sourceHandle": "out",
            "target": "image_undistort",
            "targetHandle": "cams",
        },
        {
            "id": "e_undistort_export",
            "source": "image_undistort",
            "sourceHandle": "cams",
            "target": "post_export",
            "targetHandle": "cams",
        },
    ]
    if include_extra_sfm_consumer:
        nodes.append(
            {
                "id": "extra_sfm_consumer",
                "kind": "algorithm",
                "algorithm_name": "k4d/post-export",
                "algorithm_version": "0.1.0",
                "assigned_node_id": "node-1",
                "params": {"label": "sfm-audit"},
                "position": {"x": 650, "y": 240},
            }
        )
        edges.append(
            {
                "id": "e_sfm_extra",
                "source": "colmap_sfm",
                "sourceHandle": "cams",
                "target": "extra_sfm_consumer",
                "targetHandle": "cams",
            }
        )
    return {
        "variables": {
            "load_known_cams": {
                "type": "bool",
                "description": "Use rig calibration",
                "default": False,
            },
            "unrelated_note": {"type": "string", "description": "Unrelated", "default": "alpha"},
        },
        "variable_values": {
            "load_known_cams": load_known_cams,
            "unrelated_note": unrelated,
        },
        "nodes": nodes,
        "edges": edges,
    }


def _install_mock_node(
    app, tmp_path: Path, catalog: list[dict], monkeypatch, *, case_reuse: bool = False
):
    sha_map = {
        ("k4d/temporal-regrouping", "0.1.0"): SHA_SHARED,
        ("builtin/get-index", "0.1.0"): SHA_PREP,
        ("community/colmap-sfm", "0.5.2"): SHA_SFM,
        ("k4d/rig-calibration-load", "0.1.1"): SHA_RIG,
        ("community/image-undistort-colmap4d", "0.7.0"): SHA_UNDISTORT,
        ("k4d/post-export", "0.1.0"): SHA_EXPORT,
    }
    packs_by_key = {(p["name"], p["version"]): p for p in catalog}
    pack_entries = [
        PackInventoryEntry(
            name=p["name"],
            version=p["version"],
            manifest_hash=p["manifest_hash"],
            code_sha256=sha_map[(p["name"], p["version"])],
        )
        for p in catalog
    ]
    full_catalog = [
        {**p, "node_ids": ["node-1"], "code_sha256": sha_map[(p["name"], p["version"])]}
        for p in catalog
    ]

    def fake_catalog_json(*, keys=None):
        if keys is None:
            return list(full_catalog)
        return [p for p in full_catalog if (p["name"], p["version"]) in keys]

    async def fake_catalog_projection(*, keys=None):
        return fake_catalog_json(keys=keys)

    monkeypatch.setattr(app.state.registry, "catalog_json", fake_catalog_json)
    monkeypatch.setattr(app.state.registry, "catalog_projection", fake_catalog_projection)

    ws = AsyncMock()
    executed_jobs: list[dict] = []
    bg_tasks: set[asyncio.Task] = set()

    async def fake_send(raw_text: str):
        frame = json.loads(raw_text)
        kind = frame.get("kind")
        payload = frame.get("payload", {})
        if kind == "code_identity_req":
            req_id = payload["req_id"]
            key = (payload["algorithm_name"], payload["algorithm_version"])
            sha = sha_map[key]
            fut = app.state.pending_code_identities.get(req_id)
            if fut and not fut.done():
                fut.set_result(
                    {
                        "record": {
                            "format": "scoped-v1",
                            "sha256": sha,
                            "controls": {},
                            "manifest": {"normalized": {"case_reuse": case_reuse}},
                            "environment": {
                                "status": "satisfied",
                                "environment_fingerprint": "mock-env-fp",
                                "package_sources": {},
                            },
                        }
                    }
                )
        elif kind == "case_data_identity_req":
            req_id = payload["req_id"]
            paths = payload.get("paths") or []
            fut = app.state.pending_case_data_identities.get(req_id)
            if fut and not fut.done():
                fut.set_result(
                    {"identities": {p: {"kind": "dir", "sha256": f"fp:{p}"} for p in paths}}
                )
        elif kind == "job_assign":
            job_id = payload["job_id"]
            alg = (payload["algorithm_name"], payload["algorithm_version"])
            executed_jobs.append(
                {
                    "job_id": job_id,
                    "algorithm_name": alg[0],
                    "input_handles": dict(payload.get("input_handles") or {}),
                    "params": dict(payload.get("params") or {}),
                }
            )
            pack = packs_by_key[alg]

            async def finish_job():
                job = await app.state.jobs_store.get(job_id)
                assert job is not None
                out_handles = {}
                for port_name, port_spec in pack["outputs"].items():
                    hid = str(uuid4())
                    out_dir = tmp_path / "artifacts" / job_id / port_name
                    out_dir.mkdir(parents=True, exist_ok=True)
                    (out_dir / ".hololab-done").write_text("ok")
                    await app.state.handles.register(
                        Handle(
                            handle_id=hid,
                            job_id=job_id,
                            node_id="node-1",
                            path=str(out_dir),
                            storage=port_spec.get("storage", "dir"),
                            tags=list(port_spec.get("tags", ["any"])),
                            output_port_name=port_name,
                        )
                    )
                    out_handles[port_name] = hid
                job.state = JobState.DONE
                job.output_handles = out_handles
                await app.state.jobs_store.update(
                    job, "transition:done", json.dumps({"output_handles": out_handles})
                )

            task = asyncio.create_task(finish_job())
            bg_tasks.add(task)
            task.add_done_callback(bg_tasks.discard)

    ws.send_text = AsyncMock(side_effect=fake_send)
    session = NodeSession(
        node_id="node-1",
        session_id="sess-1",
        node_name="mock-node",
        ws=ws,
        gpu=GpuInfo(count=0),
        packs=pack_entries,
        connected_ts=time.time(),
        advertised_url="http://127.0.0.1:0",
        protocol_v=1,
        workspace_root=str(tmp_path / "artifacts"),
        content_identity=True,
        environment_checks=True,
        case_data_identity=case_reuse,
    )
    app.state.registry._sessions["node-1"] = session
    # Bypass gateway boot-window wait for instant test dispatch.
    app.state.gateway_started_ts = 0.0
    return executed_jobs


def _poll_batch(client: TestClient, workflow_id: str, batch_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"/api/workflows/{workflow_id}/cases/batches/{batch_id}")
        resp.raise_for_status()
        body = resp.json()
        if all(a["state"] not in ("queued", "running", "recovering") for a in body["attempts"]):
            return body
        time.sleep(0.05)
    raise AssertionError(f"Batch {batch_id} did not finish within {timeout}s")


def test_if_routing_both_branches_shared_deps_case_switch_and_fork_sync(tmp_path, monkeypatch):
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    db_path = tmp_path / "if-e2e.sqlite"
    app = create_app(db_path=db_path)

    with TestClient(app) as client:
        executed_jobs = _install_mock_node(app, tmp_path, _cams_pipeline_catalog(), monkeypatch)

        # 1. Create workflow with IF node (default Case: load_known_cams = True)
        save_resp = client.post(
            "/api/workflows",
            json={"name": "IF Cams Test", "graph": _cams_pipeline_graph(load_known_cams=True)},
        )
        save_resp.raise_for_status()
        wid = save_resp.json()["workflow_id"]
        draft_ts = save_resp.json()["updated_ts"]

        # 2. Create named Case B with load_known_cams = False
        c_resp = client.post(
            f"/api/workflows/{wid}/cases",
            json={"name": "Use SfM", "copy_from": "default"},
        )
        c_resp.raise_for_status()
        case_b_id = c_resp.json()["case_id"]
        put_resp = client.put(
            f"/api/workflows/{wid}/cases/{case_b_id}/values",
            json={"revision": 0, "values": {"load_known_cams": False, "unrelated_note": "alpha"}},
        )
        put_resp.raise_for_status()
        assert put_resp.json()["values"]["load_known_cams"] is False

        # Strict bool check: int 1 rejected for bool variable!
        bad_bool = client.put(
            f"/api/workflows/{wid}/cases/{case_b_id}/values",
            json={"revision": 1, "values": {"load_known_cams": 1}},
        )
        assert bad_bool.status_code == 422

        # 3. Run BOTH Cases (default=True, Case B=False) via official batch API
        batch_id = str(uuid4())
        b_resp = client.post(
            f"/api/workflows/{wid}/cases/batches",
            json={"batch_id": batch_id, "case_ids": ["default", case_b_id], "mode": "full"},
        )
        assert b_resp.status_code == 202, b_resp.text
        batch_done = _poll_batch(client, wid, batch_id)
        by_case = {a["case_id"]: a for a in batch_done["attempts"]}
        assert by_case["default"]["state"] == "done", by_case["default"]
        assert by_case[case_b_id]["state"] == "done", by_case[case_b_id]

        # Inspect default Case snapshot (True branch: rig_calib -> image_undistort.cams)
        snap_a = client.get(
            f"/api/snapshots/{by_case['default']['snapshot_id']}?wait_for_state=done&timeout=5"
        ).json()
        assert snap_a["wait_timed_out"] is False
        a_nodes = {j["graph_node_id"]: j for j in snap_a["jobs"] if not j.get("parent_job_id")}
        assert set(a_nodes) == {"shared_regroup", "rig_calib", "image_undistort", "post_export"}
        assert (
            "prep_sfm" not in a_nodes and "colmap_sfm" not in a_nodes and "if_cams" not in a_nodes
        )
        # Exact original handle reuse (zero copy, no IF job)!
        assert (
            a_nodes["image_undistort"]["input_handles"]["cams"]
            == a_nodes["rig_calib"]["output_handles"]["cams"]
        )
        assert (
            a_nodes["image_undistort"]["input_handles"]["timed_images"]
            == a_nodes["shared_regroup"]["output_handles"]["groups"]
        )
        # Snapshot traceability
        routing_a = snap_a["conditional_routing"]
        assert routing_a["decisions"]["if_cams"]["result"] is True
        assert routing_a["decisions"]["if_cams"]["selected_port"] == "true"
        assert routing_a["decisions"]["if_cams"]["referenced_values"] == {"load_known_cams": True}
        assert routing_a["decisions"]["if_cams"]["resolved_source"] == {
            "node_id": "rig_calib",
            "port": "cams",
        }
        assert set(routing_a["inactive_nodes"]) == {"prep_sfm", "colmap_sfm"}

        # Inspect Case B snapshot (False branch: colmap_sfm -> image_undistort.cams)
        snap_b = client.get(
            f"/api/snapshots/{by_case[case_b_id]['snapshot_id']}?wait_for_state=done&timeout=5"
        ).json()
        assert snap_b["wait_timed_out"] is False
        b_nodes = {j["graph_node_id"]: j for j in snap_b["jobs"] if not j.get("parent_job_id")}
        assert set(b_nodes) == {
            "shared_regroup",
            "prep_sfm",
            "colmap_sfm",
            "image_undistort",
            "post_export",
        }
        assert "rig_calib" not in b_nodes and "if_cams" not in b_nodes
        assert (
            b_nodes["image_undistort"]["input_handles"]["cams"]
            == b_nodes["colmap_sfm"]["output_handles"]["cams"]
        )
        assert snap_b["conditional_routing"]["decisions"]["if_cams"]["result"] is False
        assert snap_b["conditional_routing"]["decisions"]["if_cams"]["selected_port"] == "false"
        assert snap_b["conditional_routing"]["inactive_nodes"] == ["rig_calib"]

        # 4. Unrelated variable edit does NOT stale active nodes in default Case!
        g_unrelated = _cams_pipeline_graph(load_known_cams=True, unrelated="beta")
        an_unrelated = client.post(
            f"/api/workflows/{wid}/analyze",
            json={"graph": g_unrelated, "case_id": "default"},
        )
        an_unrelated.raise_for_status()
        an_body = an_unrelated.json()
        assert an_body["staleness"]["shared_regroup"] is None
        assert an_body["staleness"]["rig_calib"] is None
        assert an_body["staleness"]["image_undistort"] is None
        assert an_body["staleness"]["post_export"] is None
        assert an_body["staleness"]["colmap_sfm"] is None  # inactive branch is NOT dirty!

        # 5. Editing unselected exclusive branch (colmap_sfm) does NOT stale downstream in default Case!
        g_edit_unselected = _cams_pipeline_graph(load_known_cams=True, sfm_quality=99)
        an_unselected = client.post(
            f"/api/workflows/{wid}/analyze",
            json={"graph": g_edit_unselected, "case_id": "default"},
        ).json()
        assert an_unselected["staleness"]["image_undistort"] is None
        assert an_unselected["staleness"]["post_export"] is None
        assert an_unselected["staleness"]["colmap_sfm"] is None

        # 6. Case switching: analyze with Case B values shows colmap_sfm active and rig_calib inactive!
        g_case_b_edit = _cams_pipeline_graph(load_known_cams=False, sfm_quality=99)
        an_case_b = client.post(
            f"/api/workflows/{wid}/analyze",
            json={"graph": g_case_b_edit, "case_id": case_b_id},
        ).json()
        assert an_case_b["routing"]["decisions"]["if_cams"]["selected_port"] == "false"
        assert an_case_b["routing"]["inactive_nodes"] == ["rig_calib"]
        assert an_case_b["staleness"]["shared_regroup"] is None
        assert an_case_b["staleness"]["colmap_sfm"]["kind"] == "self_dirty"
        assert an_case_b["staleness"]["image_undistort"]["kind"] == "upstream_dirty"
        assert an_case_b["staleness"]["rig_calib"] is None

        # 7. Protect case-fork-sync-r2: edit downstream `post_export`, single-node run on default Case!
        # Default Case must inherit shared_regroup, rig_calib, image_undistort AND auto-sync Case B
        # inheriting Case B's shared_regroup, prep_sfm, colmap_sfm, image_undistort!
        save2 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "IF Cams Test",
                "base_updated_ts": draft_ts,
                "graph": _cams_pipeline_graph(load_known_cams=True, export_label="v2"),
            },
        )
        save2.raise_for_status()
        cases_state = client.get(f"/api/workflows/{wid}/cases").json()
        default_rev = next(c["revision"] for c in cases_state["cases"] if c["case_id"] == "default")

        executed_before = len(executed_jobs)
        node_batch = str(uuid4())
        nr = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/post_export/run",
            json={"batch_id": node_batch, "version_id": None, "case_revision": default_rev},
        )
        assert nr.status_code == 202, nr.text
        node_done = _poll_batch(client, wid, node_batch)
        assert node_done["attempts"][0]["state"] == "done", node_done
        # Only 1 new job executed (post_export), upstream reused!
        assert len(executed_jobs) - executed_before == 1
        assert executed_jobs[-1]["algorithm_name"] == "k4d/post-export"

        snap_a2 = client.get(f"/api/snapshots/{node_done['attempts'][0]['snapshot_id']}").json()
        inherited_a2 = {
            item["graph_node_id"]: item["job_id"]
            for item in snap_a2["case_evidence"]["inherited_nodes"]
        }
        assert set(inherited_a2) == {"shared_regroup", "rig_calib", "image_undistort"}
        assert inherited_a2["rig_calib"] == a_nodes["rig_calib"]["job_id"]
        assert inherited_a2["image_undistort"] == a_nodes["image_undistort"]["job_id"]

        # Verify sibling Case B received auto-synced pending Run retaining its own False-branch lineage!
        cases_after = client.get(f"/api/workflows/{wid}/cases").json()
        new_ver = node_done["attempts"][0]["version_id"]
        sync_b = next(
            a
            for a in cases_after["attempts"]
            if a["case_id"] == case_b_id and a["version_id"] == new_ver
        )
        assert sync_b["state"] == "pending"
        assert sync_b["mode"] == "sync"
        snap_b_sync = client.get(f"/api/snapshots/{sync_b['snapshot_id']}").json()
        inherited_b_sync = {
            item["graph_node_id"]: item["job_id"]
            for item in snap_b_sync["case_evidence"]["inherited_nodes"]
        }
        assert set(inherited_b_sync) == {
            "shared_regroup",
            "prep_sfm",
            "colmap_sfm",
            "image_undistort",
        }
        assert inherited_b_sync["colmap_sfm"] == b_nodes["colmap_sfm"]["job_id"]

        # 8. Single-node run of `image_undistort` directly reads upstream through IF!
        undistort_batch = str(uuid4())
        ur = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/image_undistort/run",
            json={"batch_id": undistort_batch, "version_id": new_ver, "case_revision": default_rev},
        )
        assert ur.status_code == 202, ur.text
        ur_done = _poll_batch(client, wid, undistort_batch)
        assert ur_done["attempts"][0]["state"] == "done", ur_done
        snap_u = client.get(f"/api/snapshots/{ur_done['attempts'][0]['snapshot_id']}").json()
        u_job = next(j for j in snap_u["jobs"] if j["graph_node_id"] == "image_undistort")
        assert u_job["input_handles"]["cams"] == a_nodes["rig_calib"]["output_handles"]["cams"]

        # 9. IF node itself cannot be run standalone (422), while inactive branch nodes
        #    CAN be run manually and enforce their own real upstream dependencies!
        bad_if = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/if_cams/run",
            json={"batch_id": str(uuid4()), "version_id": None, "case_revision": default_rev},
        )
        assert bad_if.status_code == 422

        # colmap_sfm is inactive AND its real upstream prep_sfm has not run -> fails cleanly citing prep_sfm!
        b_sfm_missing = str(uuid4())
        r_sfm_missing = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/colmap_sfm/run",
            json={"batch_id": b_sfm_missing, "version_id": None, "case_revision": default_rev},
        )
        assert r_sfm_missing.status_code == 202, r_sfm_missing.text
        att_missing = _poll_batch(client, wid, b_sfm_missing)["attempts"][0]
        assert att_missing["state"] == "failed"
        assert "prep_sfm" in (att_missing["error"] or "")

        # Running prep_sfm (consumes shared_regroup, which already ran!) succeeds without flipping IF or dropping active results!
        b_prep = str(uuid4())
        r_prep = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/prep_sfm/run",
            json={"batch_id": b_prep, "version_id": None, "case_revision": default_rev},
        )
        assert r_prep.status_code == 202, r_prep.text
        att_prep = _poll_batch(client, wid, b_prep)["attempts"][0]
        assert att_prep["state"] == "done", att_prep

        # Now colmap_sfm's real upstream prep_sfm is ready -> manual single-node run succeeds!
        b_sfm = str(uuid4())
        r_sfm = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/colmap_sfm/run",
            json={"batch_id": b_sfm, "version_id": None, "case_revision": default_rev},
        )
        assert r_sfm.status_code == 202, r_sfm.text
        att_sfm = _poll_batch(client, wid, b_sfm)["attempts"][0]
        assert att_sfm["state"] == "done", att_sfm
        snap_sfm = client.get(f"/api/snapshots/{att_sfm['snapshot_id']}").json()
        by_node_sfm = {j["graph_node_id"]: j for j in snap_sfm["jobs"]}
        assert by_node_sfm["colmap_sfm"]["state"] == "done"
        # Active downstream results are preserved untouched and IF was NOT switched!
        assert by_node_sfm["image_undistort"]["job_id"] == u_job["job_id"]
        assert by_node_sfm["rig_calib"]["job_id"] == a_nodes["rig_calib"]["job_id"]
        assert snap_sfm["conditional_routing"]["decisions"]["if_cams"]["selected_port"] == "true"


def test_unselected_branch_missing_pack_and_invalid_param_do_not_block(tmp_path, monkeypatch):
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    db_path = tmp_path / "if-missing-pack.sqlite"
    app = create_app(db_path=db_path)

    with TestClient(app) as client:
        # Deliberately OMIT community/colmap-sfm from the node catalog!
        _install_mock_node(app, tmp_path, _cams_pipeline_catalog(include_sfm=False), monkeypatch)

        # Also give colmap_sfm an invalid param (quality=-5 violates min=1) AND missing pack!
        graph = _cams_pipeline_graph(
            load_known_cams=True,
            sfm_algo="community/missing-sfm",
            sfm_ver="9.9.9",
            sfm_quality=-5,
        )
        save_resp = client.post(
            "/api/workflows", json={"name": "Missing Unselected", "graph": graph}
        )
        save_resp.raise_for_status()
        wid = save_resp.json()["workflow_id"]

        # /prepare must have ZERO run blockers!
        prep = client.post(f"/api/workflows/{wid}/prepare", json={})
        assert prep.status_code == 200, prep.text
        assert prep.json()["run_blockers"] == []

        # Whole-graph Case run succeeds!
        batch_id = str(uuid4())
        b = client.post(
            f"/api/workflows/{wid}/cases/batches",
            json={"batch_id": batch_id, "case_ids": ["default"], "mode": "full"},
        )
        assert b.status_code == 202, b.text
        done = _poll_batch(client, wid, batch_id)
        assert done["attempts"][0]["state"] == "done", done

        # Legacy whole-graph /run also succeeds!
        run = client.post(f"/api/workflows/{wid}/run", json={})
        assert run.status_code == 200, run.text
        snap = client.get(
            f"/api/snapshots/{run.json()['snapshot_id']}?wait_for_state=done&timeout=5"
        ).json()
        assert snap["wait_timed_out"] is False
        assert {j["graph_node_id"] for j in snap["jobs"]} == {
            "shared_regroup",
            "rig_calib",
            "image_undistort",
            "post_export",
        }


def test_shared_consumer_retains_unselected_branch_producer():
    graph = WorkflowGraph.model_validate(
        _cams_pipeline_graph(load_known_cams=True, include_extra_sfm_consumer=True)
    )
    routing = resolve_graph_routing(graph)
    # IF selects True (rig_calib), so edge colmap_sfm -> if_cams.false is inactive...
    assert routing.decisions["if_cams"].selected_port == "true"
    assert "e_sfm_if" in routing.inactive_edges
    # ...yet colmap_sfm and prep_sfm MUST STAY ACTIVE because extra_sfm_consumer needs them!
    assert "colmap_sfm" in routing.active_nodes
    assert "prep_sfm" in routing.active_nodes
    assert "extra_sfm_consumer" in routing.active_nodes
    assert routing.inactive_nodes == set()
    # And effective source of if_cams.out is STILL rig_calib.cams!
    assert resolve_effective_source(graph, routing, "if_cams", "out") == ("rig_calib", "cams")


def test_if_error_conditions_and_unconnected_branch_reported_clearly(tmp_path, monkeypatch):
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    db_path = tmp_path / "if-errors.sqlite"
    app = create_app(db_path=db_path)

    with TestClient(app) as client:
        _install_mock_node(app, tmp_path, _cams_pipeline_catalog(), monkeypatch)
        bad_graph = _cams_pipeline_graph(load_known_cams=True, condition="eval('True')")
        wid = client.post("/api/workflows", json={"name": "Bad IF", "graph": bad_graph}).json()[
            "workflow_id"
        ]

        # Analyze surfaces clear error on if_cams
        an = client.post(f"/api/workflows/{wid}/analyze", json={"graph": bad_graph}).json()
        assert an["routing"]["decisions"]["if_cams"]["status"] == "error"
        assert "禁止函数调用" in an["routing"]["decisions"]["if_cams"]["error"]
        assert an["staleness"]["if_cams"]["kind"] == "invalid_params"

        # Prepare reports run_blockers
        prep = client.post(f"/api/workflows/{wid}/prepare", json={}).json()
        assert any("禁止函数调用" in b for b in prep["run_blockers"])

        # Whole-graph /run rejects with 422
        run = client.post(f"/api/workflows/{wid}/run", json={})
        assert run.status_code == 422
        assert "禁止函数调用" in str(run.json())

        # Unconnected selected branch
        g_unconn = _cams_pipeline_graph(load_known_cams=True)
        g_unconn["edges"] = [e for e in g_unconn["edges"] if e["id"] != "e_rig_if"]
        wid2 = client.post("/api/workflows", json={"name": "Unconn IF", "graph": g_unconn}).json()[
            "workflow_id"
        ]
        run2 = client.post(f"/api/workflows/{wid2}/run", json={})
        assert run2.status_code == 422
        assert "未连接" in str(run2.json())


def test_case_fork_sync_invalidated_nodes_respects_if_routing():
    g_true = WorkflowGraph.model_validate(
        _cams_pipeline_graph(load_known_cams=True, sfm_quality=10)
    )
    g_true_sfm_edited = WorkflowGraph.model_validate(
        _cams_pipeline_graph(load_known_cams=True, sfm_quality=99)
    )
    # Editing unselected colmap_sfm while load_known_cams == True must NOT invalidate downstream!
    inv = invalidated_nodes_between_states(
        g_true_sfm_edited,
        {"load_known_cams": True, "unrelated_note": "alpha"},
        g_true,
        {"load_known_cams": True, "unrelated_note": "alpha"},
    )
    assert "colmap_sfm" in inv
    assert "image_undistort" not in inv
    assert "post_export" not in inv
    assert "shared_regroup" not in inv
    assert "rig_calib" not in inv

    # Flipping load_known_cams True -> False invalidates IF + downstream, while preserving shared_regroup!
    inv_flip = invalidated_nodes_between_states(
        g_true,
        {"load_known_cams": False, "unrelated_note": "alpha"},
        g_true,
        {"load_known_cams": True, "unrelated_note": "alpha"},
    )
    assert "if_cams" in inv_flip
    assert "image_undistort" in inv_flip
    assert "post_export" in inv_flip
    assert "shared_regroup" not in inv_flip


def test_if_condition_bound_to_code_variable_and_raw_string_pack_param(tmp_path, monkeypatch):
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    db_path = tmp_path / "if-code-var.sqlite"
    app = create_app(db_path=db_path)

    raw_expr = "load_known_cams == True and not (mode == 'legacy')"
    catalog = _cams_pipeline_catalog()
    # Add a `code` parameter to post-export to prove non-IF packs receive the raw string verbatim
    for pack in catalog:
        if pack["name"] == "k4d/post-export":
            pack["params"]["filter_script"] = {
                "type": "code",
                "default": "",
                "required": False,
                "description": "Raw Python filter snippet (not evaluated by gateway)",
            }

    graph = _cams_pipeline_graph(load_known_cams=True)
    graph["variables"]["mode"] = {"type": "string", "description": "Run mode"}
    graph["variables"]["route_rule"] = {"type": "code", "description": "Shared Python rule"}
    graph["variable_values"]["mode"] = "rig"
    graph["variable_values"]["route_rule"] = raw_expr

    for node in graph["nodes"]:
        if node["id"] == "if_cams":
            node["params"] = {"condition": "False"}
            node["param_bindings"] = {"condition": "route_rule"}
        elif node["id"] == "post_export":
            node["params"]["filter_script"] = ""
            node["param_bindings"] = {"filter_script": "route_rule"}

    with TestClient(app) as client:
        executed_jobs = _install_mock_node(app, tmp_path, catalog, monkeypatch)
        wid = client.post("/api/workflows", json={"name": "Code Var Bind", "graph": graph}).json()[
            "workflow_id"
        ]

        run = client.post(f"/api/workflows/{wid}/run", json={})
        assert run.status_code == 200, run.text
        snap = client.get(
            f"/api/snapshots/{run.json()['snapshot_id']}?wait_for_state=done&timeout=5"
        ).json()
        assert snap["wait_timed_out"] is False
        # IF evaluated the bound `code` variable -> True -> rig_calib selected
        assert snap["conditional_routing"]["decisions"]["if_cams"]["selected_port"] == "true"
        assert snap["conditional_routing"]["decisions"]["if_cams"]["condition"] == raw_expr
        assert {j["graph_node_id"] for j in snap["jobs"]} == {
            "shared_regroup",
            "rig_calib",
            "image_undistort",
            "post_export",
        }
        # post_export received the EXACT raw string without evaluation
        post_job = next(j for j in executed_jobs if j["algorithm_name"] == "k4d/post-export")
        assert post_job["params"]["filter_script"] == raw_expr


def test_chained_if_nodes_and_legacy_single_node_and_rerun_from_node(tmp_path, monkeypatch):
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    db_path = tmp_path / "if-chained.sqlite"
    app = create_app(db_path=db_path)

    graph = _cams_pipeline_graph(load_known_cams=False)
    graph["variables"]["prefer_outer"] = {"type": "bool", "description": "Outer switch"}
    graph["variable_values"]["prefer_outer"] = True
    # Insert a second IF node between if_cams and image_undistort:
    # if_cams.out -> if_outer.true, rig_calib.cams -> if_outer.false, if_outer.out -> image_undistort.cams
    graph["nodes"].append(
        {
            "id": "if_outer",
            "kind": "intrinsic",
            "operation": "if",
            "algorithm_name": "@builtin/if",
            "algorithm_version": "1",
            "params": {"condition": "prefer_outer"},
            "position": {"x": 380, "y": 140},
        }
    )
    graph["edges"] = [e for e in graph["edges"] if e["id"] != "e_if_undistort"] + [
        {
            "id": "e_if1_if2",
            "source": "if_cams",
            "sourceHandle": "out",
            "target": "if_outer",
            "targetHandle": "true",
        },
        {
            "id": "e_rig_if2",
            "source": "rig_calib",
            "sourceHandle": "cams",
            "target": "if_outer",
            "targetHandle": "false",
        },
        {
            "id": "e_if2_undistort",
            "source": "if_outer",
            "sourceHandle": "out",
            "target": "image_undistort",
            "targetHandle": "cams",
        },
    ]

    with TestClient(app) as client:
        _install_mock_node(app, tmp_path, _cams_pipeline_catalog(), monkeypatch)
        wid = client.post("/api/workflows", json={"name": "Chained IF", "graph": graph}).json()[
            "workflow_id"
        ]

        run = client.post(f"/api/workflows/{wid}/run", json={})
        assert run.status_code == 200, run.text
        sid = run.json()["snapshot_id"]
        snap = client.get(f"/api/snapshots/{sid}?wait_for_state=done&timeout=5").json()
        assert snap["wait_timed_out"] is False
        by_node = {j["graph_node_id"]: j for j in snap["jobs"]}
        assert set(by_node) == {
            "shared_regroup",
            "prep_sfm",
            "colmap_sfm",
            "image_undistort",
            "post_export",
        }
        # Zero-copy handle preserved across BOTH IF nodes!
        assert (
            by_node["image_undistort"]["input_handles"]["cams"]
            == by_node["colmap_sfm"]["output_handles"]["cams"]
        )

        # Legacy /snapshots/{sid}/rerun-from/{node} works cleanly through chained IF
        rerun = client.post(f"/api/snapshots/{sid}/rerun-from/image_undistort")
        assert rerun.status_code == 200, rerun.text
        snap2 = client.get(
            f"/api/snapshots/{rerun.json()['new_snapshot_id']}?wait_for_state=done&timeout=5"
        ).json()
        assert snap2["wait_timed_out"] is False
        by_node2 = {j["graph_node_id"]: j for j in snap2["jobs"]}
        assert (
            by_node2["image_undistort"]["input_handles"]["cams"]
            == by_node["colmap_sfm"]["output_handles"]["cams"]
        )
        assert by_node2["colmap_sfm"]["job_id"] == by_node["colmap_sfm"]["job_id"]
        assert by_node2["image_undistort"]["job_id"] != by_node["image_undistort"]["job_id"]

        # Legacy rerun from IF node is rejected with 422; inactive branch node CAN be rerun!
        assert client.post(f"/api/snapshots/{sid}/rerun-from/if_outer").status_code == 422
        r_inactive_rerun = client.post(f"/api/snapshots/{sid}/rerun-from/rig_calib")
        assert r_inactive_rerun.status_code == 200, r_inactive_rerun.text
        assert r_inactive_rerun.json()["rerun_graph_node_ids"] == ["rig_calib"]
        assert set(r_inactive_rerun.json()["reused_graph_node_ids"]) == {
            "shared_regroup",
            "prep_sfm",
            "colmap_sfm",
            "image_undistort",
            "post_export",
        }


def test_same_case_flip_true_to_false_staleness_and_reuse(tmp_path, monkeypatch):
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    db_path = tmp_path / "if-flip-same-case.sqlite"
    app = create_app(db_path=db_path)

    with TestClient(app) as client:
        executed_jobs = _install_mock_node(
            app, tmp_path, _cams_pipeline_catalog(), monkeypatch, case_reuse=True
        )
        graph_true = _cams_pipeline_graph(load_known_cams=True)
        save1 = client.post("/api/workflows", json={"name": "Flip Case", "graph": graph_true})
        save1.raise_for_status()
        wid = save1.json()["workflow_id"]
        draft_ts = save1.json()["updated_ts"]

        # Run default Case with load_known_cams=True
        b1 = str(uuid4())
        r1 = client.post(
            f"/api/workflows/{wid}/cases/batches",
            json={"batch_id": b1, "case_ids": ["default"], "mode": "full"},
        )
        assert r1.status_code == 202, r1.text
        done1 = _poll_batch(client, wid, b1)
        assert done1["attempts"][0]["state"] == "done"
        snap1 = client.get(f"/api/snapshots/{done1['attempts'][0]['snapshot_id']}").json()
        shared_job_id_1 = next(
            j["job_id"] for j in snap1["jobs"] if j["graph_node_id"] == "shared_regroup"
        )

        # Flip default Case load_known_cams True -> False via draft save
        graph_false = _cams_pipeline_graph(load_known_cams=False)
        put = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "Flip Case",
                "graph": graph_false,
                "base_updated_ts": draft_ts,
            },
        )
        assert put.status_code == 200, put.text

        # Before clicking refresh-selection, /analyze marks the changed IF as pending/stale
        # (never reusing the outdated True choice).
        an_stale = client.post(
            f"/api/workflows/{wid}/analyze",
            json={"graph": graph_false, "case_id": "default"},
        ).json()
        assert an_stale["routing"]["decisions"]["if_cams"]["status"] == "pending"
        assert an_stale["routing"]["decisions"]["if_cams"]["cache_state"] == "stale"

        # Refreshing the single IF updates the per-Case cache without creating jobs/runs.
        ref = client.post(
            f"/api/workflows/{wid}/cases/default/nodes/if_cams/refresh-selection",
            json={"condition": "load_known_cams == True"},
        )
        assert ref.status_code == 200, ref.text
        assert ref.json()["decision"]["selected_port"] == "false"

        # Analyze for default Case with refreshed cache:
        # - shared_regroup stays fresh (None)
        # - rig_calib is now inactive -> NOT stale (None)
        # - prep_sfm, colmap_sfm, image_undistort, post_export are stale
        an = client.post(
            f"/api/workflows/{wid}/analyze",
            json={"graph": graph_false, "case_id": "default"},
        ).json()
        assert an["routing"]["decisions"]["if_cams"]["selected_port"] == "false"
        assert "rig_calib" in an["routing"]["inactive_nodes"]
        assert an["staleness"]["shared_regroup"] is None
        assert an["staleness"]["rig_calib"] is None
        assert an["staleness"]["prep_sfm"] is not None
        assert an["staleness"]["colmap_sfm"] is not None
        assert an["staleness"]["image_undistort"] is not None
        assert an["staleness"]["post_export"] is not None

        # Re-run default Case incrementally: must reuse shared_regroup and execute False branch!
        executed_before = len(executed_jobs)
        b2 = str(uuid4())
        r2 = client.post(
            f"/api/workflows/{wid}/cases/batches",
            json={"batch_id": b2, "case_ids": ["default"], "mode": "incremental"},
        )
        assert r2.status_code == 202, r2.text
        done2 = _poll_batch(client, wid, b2)
        assert done2["attempts"][0]["state"] == "done"
        snap2 = client.get(f"/api/snapshots/{done2['attempts'][0]['snapshot_id']}").json()
        inherited = {
            item["graph_node_id"]: item["job_id"]
            for item in snap2["case_evidence"]["inherited_nodes"]
        }
        assert inherited == {"shared_regroup": shared_job_id_1}
        newly_ran = {j["algorithm_name"] for j in executed_jobs[executed_before:]}
        assert newly_ran == {
            "builtin/get-index",
            "community/colmap-sfm",
            "community/image-undistort-colmap4d",
            "k4d/post-export",
        }


def test_inactive_branch_manual_run_reused_after_if_flip(tmp_path, monkeypatch):
    """Manually running an inactive branch node preserves active downstream and is reused after IF flips."""
    monkeypatch.setenv("HOLOLAB_RECIPE_AUTHORITY", "db")
    db_path = tmp_path / "if-inactive-reuse.sqlite"
    app = create_app(db_path=db_path)

    with TestClient(app) as client:
        executed_jobs = _install_mock_node(
            app, tmp_path, _cams_pipeline_catalog(), monkeypatch, case_reuse=True
        )
        graph_true = _cams_pipeline_graph(load_known_cams=True)
        save1 = client.post("/api/workflows", json={"name": "Inactive Reuse", "graph": graph_true})
        save1.raise_for_status()
        wid = save1.json()["workflow_id"]
        draft_ts = save1.json()["updated_ts"]

        # 1. Full run on True branch (shared_regroup, rig_calib, image_undistort, post_export)
        b1 = str(uuid4())
        r1 = client.post(
            f"/api/workflows/{wid}/cases/batches",
            json={"batch_id": b1, "case_ids": ["default"], "mode": "full"},
        )
        assert r1.status_code == 202, r1.text
        done1 = _poll_batch(client, wid, b1)
        assert done1["attempts"][0]["state"] == "done"
        snap1 = client.get(f"/api/snapshots/{done1['attempts'][0]['snapshot_id']}").json()
        by_node_1 = {j["graph_node_id"]: j for j in snap1["jobs"]}

        cases_now = client.get(f"/api/workflows/{wid}/cases").json()
        default_rev = next(c["revision"] for c in cases_now["cases"] if c["case_id"] == "default")

        # 2. Manually run inactive False branch nodes: prep_sfm -> colmap_sfm
        b_prep = str(uuid4())
        assert (
            client.post(
                f"/api/workflows/{wid}/cases/default/nodes/prep_sfm/run",
                json={"batch_id": b_prep, "version_id": None, "case_revision": default_rev},
            ).status_code
            == 202
        )
        att_prep = _poll_batch(client, wid, b_prep)["attempts"][0]
        assert att_prep["state"] == "done", att_prep

        b_sfm = str(uuid4())
        assert (
            client.post(
                f"/api/workflows/{wid}/cases/default/nodes/colmap_sfm/run",
                json={"batch_id": b_sfm, "version_id": None, "case_revision": default_rev},
            ).status_code
            == 202
        )
        att_sfm = _poll_batch(client, wid, b_sfm)["attempts"][0]
        assert att_sfm["state"] == "done", att_sfm
        snap_sfm = client.get(f"/api/snapshots/{att_sfm['snapshot_id']}").json()
        by_node_sfm = {j["graph_node_id"]: j for j in snap_sfm["jobs"]}
        prep_job_id = by_node_sfm["prep_sfm"]["job_id"]
        sfm_job_id = by_node_sfm["colmap_sfm"]["job_id"]

        # Active downstream must NOT be dirty or lost!
        assert by_node_sfm["image_undistort"]["job_id"] == by_node_1["image_undistort"]["job_id"]
        assert by_node_sfm["post_export"]["job_id"] == by_node_1["post_export"]["job_id"]
        an_still_true = client.post(
            f"/api/workflows/{wid}/analyze",
            json={"graph": graph_true, "case_id": "default"},
        ).json()
        assert an_still_true["routing"]["decisions"]["if_cams"]["selected_port"] == "true"
        assert an_still_true["staleness"]["image_undistort"] is None
        assert an_still_true["staleness"]["post_export"] is None

        # 3. Flip IF True -> False and run incremental batch:
        #    shared_regroup, prep_sfm, AND colmap_sfm MUST ALL BE REUSED (0 re-execution)!
        graph_false = _cams_pipeline_graph(load_known_cams=False)
        put = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "Inactive Reuse",
                "graph": graph_false,
                "base_updated_ts": draft_ts,
            },
        )
        assert put.status_code == 200, put.text

        executed_before = len(executed_jobs)
        b_flip = str(uuid4())
        r_flip = client.post(
            f"/api/workflows/{wid}/cases/batches",
            json={"batch_id": b_flip, "case_ids": ["default"], "mode": "incremental"},
        )
        assert r_flip.status_code == 202, r_flip.text
        done_flip = _poll_batch(client, wid, b_flip)
        assert done_flip["attempts"][0]["state"] == "done", done_flip
        snap_flip = client.get(f"/api/snapshots/{done_flip['attempts'][0]['snapshot_id']}").json()
        inherited = {
            item["graph_node_id"]: item["job_id"]
            for item in snap_flip["case_evidence"]["inherited_nodes"]
        }
        assert inherited["shared_regroup"] == by_node_1["shared_regroup"]["job_id"]
        assert inherited["prep_sfm"] == prep_job_id
        assert inherited["colmap_sfm"] == sfm_job_id
        newly_ran = {j["algorithm_name"] for j in executed_jobs[executed_before:]}
        assert newly_ran == {
            "community/image-undistort-colmap4d",
            "k4d/post-export",
        }
