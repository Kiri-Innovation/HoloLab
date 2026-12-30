"""CPU regression tests for verified same-Case historical upstream interface validation.

Uses the REAL ``validate_prepared_graph`` and ``validate_snapshot`` (unmocked) to
verify that when an upstream legacy Pack version (e.g. ``0.8.0+``) is retired from
the live catalog while a newer version (``0.9.0+``) exists:
1. A downstream target node (e.g. ``pi4-center-two-camera``) validates and runs
   using ONLY the same Case's lineage-and-identity-verified historical declaration
   (``code_identity.manifest.normalized`` or checksum-verified ``interface_snapshot``),
   without forging ``execution.packs``, mutating ``code_identity``, or guessing
   from ``0.9.0+``.
2. Cross-Case borrowing, archived/deleted/invalidated/unexecuted same-pack nodes,
   missing/mismatched ``job_code_identities``, tampered manifests, and missing
   historical declarations all fail closed with explicit errors (never guessing
   from ``0.9.0+`` and never reporting misleading "required input is not connected").
3. Incompatible historical port tags / missing ports / truly missing edges are
   rejected; portal pass-through works; whole-graph ``target_node_id=None``
   semantics remain unchanged; and executing the retired upstream node itself
   (single-node or whole-graph) stays strictly fail-closed.
"""

from __future__ import annotations

import hashlib
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi.testclient import TestClient

from hololab.content_scope import canonical
from hololab.gateway import case_node_run, cases, device_bindings
from hololab.gateway.app import create_app
from hololab.gateway.array_assemble import port_view
from hololab.gateway.preparation import (
    extract_verified_historical_pack_handle,
    resolve_verified_historical_pack_handle,
    validate_prepared_graph,
)
from hololab.gateway.registry import NodeSession
from hololab.gateway.workflows import (
    GraphNode,
    VariableDeclaration,
    WorkflowGraph,
    _NodeScopedPackIndex,
    pack_handle_from_declaration,
    packs_by_key_from_catalog,
    validate_snapshot,
)
from hololab.protocol.messages import GpuInfo, PackInventoryEntry

SRC_SHA = "1" * 64
PI4_V080_SHA = "5" * 64
PI4_V080_DRIFTED_SHA = "7" * 64
PI4_V090_SHA = "6" * 64
CAM_SHA = "8" * 64


def _pi4_v080_normalized_manifest(
    *,
    output_port: str = "tracked_segment",
    output_tags: list[str] | None = None,
) -> dict:
    return {
        "name": "k4d/pi4-segment-track",
        "arrayable": True,
        "inputs": {"segment": {"tags": ["capture"], "storage": "dir", "required": True}},
        "outputs": {
            output_port: {
                "tags": list(output_tags if output_tags is not None else ["colmap4d"]),
                "storage": "dir",
            }
        },
        "params": {"floor_fix_x": {"type": "float", "default": 45.0}},
    }


def _make_code_identity(
    sha256: str,
    *,
    name: str,
    version: str,
    normalized_manifest: dict | None = None,
    tamper_manifest_sha: bool = False,
) -> dict:
    record: dict = {
        "format": "hololab-code-identity/v1",
        "sha256": sha256,
        "source": f"{name}@{version}",
    }
    if normalized_manifest is not None:
        m_sha = "0" * 64 if tamper_manifest_sha else canonical(normalized_manifest)
        record["manifest"] = {
            "sha256": m_sha,
            "normalized": normalized_manifest,
        }
    return record


def _make_interface_snapshot(
    *,
    name: str = "k4d/pi4-segment-track",
    version: str = "0.8.0+",
    output_port: str = "tracked_segment",
    output_tags: list[str] | None = None,
    code_sha256: str | None = PI4_V080_SHA,
) -> dict:
    contract: dict = {
        "name": name,
        "version": version,
        "arrayable": True,
        "inputs": {"segment": {"tags": ["capture"], "storage": "dir", "required": True}},
        "outputs": {
            output_port: {
                "tags": list(output_tags if output_tags is not None else ["colmap4d"]),
                "storage": "dir",
            }
        },
    }
    if code_sha256 is not None:
        contract["code_sha256"] = code_sha256
    raw = json.dumps(contract, sort_keys=True, separators=(",", ":"))
    return {
        "schemaVersion": 1,
        "declaration_json": raw,
        "sha256": hashlib.sha256(raw.encode()).hexdigest(),
    }


def _catalog(
    *,
    include_v080: bool = True,
    include_v090: bool = False,
    v080_output_tags: list[str] | None = None,
    v080_code_sha256: str | None = None,
) -> list[dict]:
    items = [
        {
            "name": "k4d/rig-capture-source",
            "version": "0.2.0",
            "manifest_hash": "m-src",
            "inputs": {},
            "outputs": {"capture": {"tags": ["capture"], "storage": "dir"}},
            "params": {"capture_dir": {"type": "path", "default": ""}},
        },
        {
            "name": "k4d/center-two-camera",
            "version": "0.2.0",
            "manifest_hash": "m-cam2",
            "inputs": {"cams": {"tags": ["colmap4d"], "storage": "dir", "required": True}},
            "outputs": {"camera": {"tags": ["colmap-single-cam"], "storage": "file"}},
            "params": {"fov_deg": {"type": "float", "default": 60.0}},
        },
    ]
    if include_v080:
        entry: dict = {
            "name": "k4d/pi4-segment-track",
            "version": "0.8.0+",
            "manifest_hash": "m-pi4-080",
            "arrayable": True,
            "inputs": {"segment": {"tags": ["capture"], "storage": "dir", "required": True}},
            "outputs": {
                "tracked_segment": {
                    "tags": list(
                        v080_output_tags if v080_output_tags is not None else ["colmap4d"]
                    ),
                    "storage": "dir",
                }
            },
            "params": {"floor_fix_x": {"type": "float", "default": 45.0}},
        }
        if v080_code_sha256 is not None:
            entry["code_sha256"] = v080_code_sha256
        items.append(entry)
    if include_v090:
        items.append(
            {
                "name": "k4d/pi4-segment-track",
                "version": "0.9.0+",
                "manifest_hash": "m-pi4-090",
                "arrayable": True,
                "inputs": {"segment": {"tags": ["capture"], "storage": "dir", "required": True}},
                "outputs": {"tracked_segment": {"tags": ["colmap4d"], "storage": "dir"}},
                "params": {"floor_fix_x": {"type": "float", "default": 45.0}},
            }
        )
    return items


def _graph(
    *,
    include_cam: bool = True,
    connect_cam: bool = True,
    cam_source_id: str = "86c1af8b",
    include_unrun_pi4: bool = False,
    via_portal: bool = False,
    include_cam2: bool = False,
    pi4_interface_snapshot: dict | None = None,
) -> WorkflowGraph:
    variables = {
        "input_dir": VariableDeclaration(type="path", description="", default="/data/default"),
        "floor_fix_x": VariableDeclaration(type="float", description="", default=45.0),
    }
    pi4_node: dict = {
        "id": "86c1af8b",
        "kind": "algorithm",
        "algorithm_name": "k4d/pi4-segment-track",
        "algorithm_version": "0.8.0+",
        "assigned_node_id": "node-1",
        "params": {"floor_fix_x": 45.0},
        "param_bindings": {"floor_fix_x": "floor_fix_x"},
        "position": {"x": 200, "y": 0},
    }
    if pi4_interface_snapshot is not None:
        pi4_node["interface_snapshot"] = pi4_interface_snapshot

    nodes: list[dict] = [
        {
            "id": "src",
            "kind": "algorithm",
            "algorithm_name": "k4d/rig-capture-source",
            "algorithm_version": "0.2.0",
            "assigned_node_id": "node-1",
            "params": {"capture_dir": ""},
            "param_bindings": {"capture_dir": "input_dir"},
            "position": {"x": 0, "y": 0},
        },
        pi4_node,
    ]
    edges: list[dict] = [
        {
            "id": "e_src_pi4",
            "source": "src",
            "sourceHandle": "capture",
            "target": "86c1af8b",
            "targetHandle": "segment",
        }
    ]
    if include_unrun_pi4:
        nodes.append(
            {
                "id": "pi4_unrun",
                "kind": "algorithm",
                "algorithm_name": "k4d/pi4-segment-track",
                "algorithm_version": "0.8.0+",
                "assigned_node_id": "node-1",
                "params": {"floor_fix_x": 45.0},
                "param_bindings": {"floor_fix_x": "floor_fix_x"},
                "position": {"x": 200, "y": 240},
            }
        )
        edges.append(
            {
                "id": "e_src_pi4_unrun",
                "source": "src",
                "sourceHandle": "capture",
                "target": "pi4_unrun",
                "targetHandle": "segment",
            }
        )
    if via_portal:
        nodes.extend(
            [
                {
                    "id": "p_in",
                    "kind": "intrinsic",
                    "operation": "portal-in",
                    "position": {"x": 350, "y": 0},
                },
                {
                    "id": "p_out",
                    "kind": "intrinsic",
                    "operation": "portal-out",
                    "params": {"portal_id": "p_in"},
                    "position": {"x": 450, "y": 0},
                },
            ]
        )
        edges.append(
            {
                "id": "e_pi4_pin",
                "source": cam_source_id,
                "sourceHandle": "tracked_segment",
                "target": "p_in",
                "targetHandle": "in",
            }
        )
    if include_cam:
        nodes.append(
            {
                "id": "pi4-center-two-camera",
                "kind": "algorithm",
                "algorithm_name": "k4d/center-two-camera",
                "algorithm_version": "0.2.0",
                "assigned_node_id": "node-1",
                "params": {"fov_deg": 60.0},
                "position": {"x": 600, "y": 0},
            }
        )
        if connect_cam:
            edges.append(
                {
                    "id": "e-pi4-seg-to-center2c",
                    "source": "p_out" if via_portal else cam_source_id,
                    "sourceHandle": "out" if via_portal else "tracked_segment",
                    "target": "pi4-center-two-camera",
                    "targetHandle": "cams",
                }
            )
    if include_cam2:
        nodes.append(
            {
                "id": "pi4-center-two-camera-2",
                "kind": "algorithm",
                "algorithm_name": "k4d/center-two-camera",
                "algorithm_version": "0.2.0",
                "assigned_node_id": "node-1",
                "params": {"fov_deg": 75.0},
                "position": {"x": 600, "y": 200},
            }
        )
        edges.append(
            {
                "id": "e-pi4-seg-to-center2c-2",
                "source": cam_source_id,
                "sourceHandle": "tracked_segment",
                "target": "pi4-center-two-camera-2",
                "targetHandle": "cams",
            }
        )
    return WorkflowGraph(variables=variables, nodes=nodes, edges=edges)


def _install_runtime_with_real_validation(
    monkeypatch,
    live_shas: dict[tuple[str, str], str | None],
    executed_runs: list[dict],
    *,
    pi4_v080_manifest: dict | None = None,
    include_manifest_in_code_identity: bool = True,
    store_manifest_in_job_jci: bool = True,
    tamper_manifest_sha: bool = False,
    live_v080_output_tags_ref: list[list[str] | None] | None = None,
    expose_v080_code_sha: bool = False,
):
    """Install fake worker execution while keeping REAL ``validate_prepared_graph``."""
    port_by_alg = {
        "k4d/rig-capture-source": ("capture", ["capture"]),
        "k4d/pi4-segment-track": ("tracked_segment", ["colmap4d"]),
        "k4d/center-two-camera": ("camera", ["colmap-single-cam"]),
    }

    def _cur_catalog() -> list[dict]:
        v080_sha = live_shas.get(("k4d/pi4-segment-track", "0.8.0+"))
        return _catalog(
            include_v080=v080_sha is not None,
            include_v090=live_shas.get(("k4d/pi4-segment-track", "0.9.0+")) is not None,
            v080_output_tags=(live_v080_output_tags_ref[0] if live_v080_output_tags_ref else None),
            v080_code_sha256=(v080_sha if expose_v080_code_sha else None),
        )

    async def fake_route(app, graph, *, required=None, **kwargs):
        routing = {}
        for node in graph.nodes:
            if node.kind == "algorithm":
                key = (node.algorithm_name, node.algorithm_version)
                if live_shas.get(key) is None:
                    if required is None or node.id in required:
                        raise ValueError(f"{node.id}: pack {key[0]}@{key[1]} unavailable")
                    node.assigned_node_id = None
                    routing[node.id] = "unavailable"
                else:
                    node.assigned_node_id = "node-1"
                    routing[node.id] = "bound"
        return {"revision": 0, "bindings": {}, "issues": [], "reports": {}, "routing": routing}

    async def fake_catalog(registry, graph):
        return _cur_catalog()

    def _build_ci(node) -> dict:
        key = (node.algorithm_name, node.algorithm_version)
        sha = live_shas.get(key)
        if not sha:
            raise ValueError(f"{node.id}: pack unavailable")
        norm = None
        if include_manifest_in_code_identity and key == ("k4d/pi4-segment-track", "0.8.0+"):
            norm = (
                pi4_v080_manifest
                if pi4_v080_manifest is not None
                else _pi4_v080_normalized_manifest()
            )
        return _make_code_identity(
            sha,
            name=node.algorithm_name,
            version=node.algorithm_version,
            normalized_manifest=norm,
            tamper_manifest_sha=tamper_manifest_sha,
        )

    async def fake_capture(app, graph, *, required=None, preverified=None):
        for node in graph.nodes:
            if node.kind != "algorithm":
                continue
            if required is not None and node.id not in required:
                continue
            node.code_identity = _build_ci(node)

    async def fake_prepare(app, graph, *, required=None, timing_id=None, **kwargs):
        # Mirrors real resolve_recipe: strips code_identity from ALL nodes and
        # populates execution["packs"] ONLY from live catalog entries.
        cat = _cur_catalog()
        cat_by_key = {(p["name"], p["version"]): p for p in cat}
        out = graph.model_copy(deep=True)
        for n in out.nodes:
            n.code_identity = None
        prepared_nodes = []
        issues = []
        selected_packs = []
        seen_keys = set()
        for node in out.nodes:
            if node.kind != "algorithm":
                continue
            key = (node.algorithm_name, node.algorithm_version)
            pack = cat_by_key.get(key)
            if pack is not None and key not in seen_keys:
                selected_packs.append(pack)
                seen_keys.add(key)
            if pack is None:
                issues.append(
                    {"node_id": node.id, "message": f"pack {key[0]}@{key[1]} unavailable"}
                )
                continue
            node.assigned_node_id = "node-1"
            if required is None or node.id in required:
                node.code_identity = _build_ci(node)
            prepared_nodes.append(node.id)
        out.execution = {
            "version": 1,
            "prepared_nodes": prepared_nodes,
            "issues": issues,
            "packs": selected_packs,
            "variable_values": dict(out.variable_values),
            "resolved_variables": dict(out.variable_values),
        }
        return out

    async def fake_run_snapshot(
        app, *, snapshot_id, graph, workflow_id, skip_graph_nodes=None, seed_outputs=None, **kwargs
    ):
        skipped = set(skip_graph_nodes or ())
        targets = [n for n in graph.nodes if n.kind == "algorithm" and n.id not in skipped]
        now = time.time()
        for target in targets:
            jid = str(uuid4())
            hid = str(uuid4())
            port_name, tags = port_by_alg[target.algorithm_name]
            wired_inputs = {}
            for edge in graph.edges:
                if edge.target == target.id:
                    src_ports = (seed_outputs or {}).get(edge.source) or {}
                    if edge.sourceHandle in src_ports:
                        wired_inputs[edge.targetHandle] = src_ports[edge.sourceHandle]
            resolved_params = dict(target.params or {})
            for p, vname in (target.param_bindings or {}).items():
                decl = graph.variables.get(vname)
                resolved_params[p] = (graph.variable_values or {}).get(
                    vname, decl.default if decl is not None else None
                )
            ci = target.code_identity or {}
            jci_payload = (
                ci
                if (store_manifest_in_job_jci and ci)
                else ({"sha256": ci["sha256"]} if ci.get("sha256") else None)
            )

            async def write_job(
                conn,
                jid=jid,
                hid=hid,
                target=target,
                port_name=port_name,
                tags=tags,
                wired_inputs=wired_inputs,
                resolved_params=resolved_params,
                jci_payload=jci_payload,
            ):
                await conn.execute(
                    "INSERT INTO jobs (job_id, workflow_id, snapshot_id, graph_node_id, node_id, "
                    "algorithm_name, algorithm_version, params_json, input_handles_json, state, "
                    "created_ts, updated_ts, started_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        jid,
                        workflow_id,
                        snapshot_id,
                        target.id,
                        "node-1",
                        target.algorithm_name,
                        target.algorithm_version,
                        json.dumps(resolved_params),
                        json.dumps(wired_inputs),
                        "done",
                        now,
                        now,
                        now,
                    ),
                )
                await conn.execute(
                    "INSERT INTO snapshot_jobs (snapshot_id, job_id, graph_node_id) VALUES (?,?,?)",
                    (snapshot_id, jid, target.id),
                )
                await conn.execute(
                    "INSERT INTO handles (handle_id, node_id, kind, tags_json, path, size_bytes, "
                    "job_id, output_port_name, created_ts) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        hid,
                        "node-1",
                        "file" if port_name == "camera" else "dir",
                        json.dumps(tags),
                        f"/ws/w/{workflow_id}/j/{jid}/{port_name}",
                        1024,
                        jid,
                        port_name,
                        now,
                    ),
                )
                if jci_payload:
                    await conn.execute(
                        "INSERT INTO job_code_identities (job_id, record_json) VALUES (?,?)",
                        (jid, json.dumps(jci_payload, sort_keys=True)),
                    )

            await app.state.db.write(write_job)
            executed_runs.append(
                {
                    "snapshot_id": snapshot_id,
                    "node_id": target.id,
                    "job_id": jid,
                    "handle_id": hid,
                    "inputs": wired_inputs,
                    "sha": ci.get("sha256"),
                }
            )

    monkeypatch.setattr(device_bindings, "resolve_devices", fake_route)
    monkeypatch.setattr(cases, "async_catalog_for_graph", fake_catalog)
    monkeypatch.setattr("hololab.gateway.case_fork_sync.async_catalog_for_graph", fake_catalog)
    monkeypatch.setattr(cases, "capture_code_identities", fake_capture)
    monkeypatch.setattr(cases, "prepare_execution", fake_prepare)
    monkeypatch.setattr(case_node_run, "prepare_execution", fake_prepare)
    # Deliberately keep REAL validate_prepared_graph!
    monkeypatch.setattr(case_node_run, "validate_prepared_graph", validate_prepared_graph)
    monkeypatch.setattr(case_node_run, "run_snapshot", fake_run_snapshot)


def _register_node(
    app,
    tmp_path,
    *,
    live_shas: dict[tuple[str, str], str | None],
    v080_output_tags: list[str] | None = None,
    expose_v080_code_sha: bool = False,
):
    v080_sha = live_shas.get(("k4d/pi4-segment-track", "0.8.0+"))
    cat = _catalog(
        include_v080=v080_sha is not None,
        include_v090=live_shas.get(("k4d/pi4-segment-track", "0.9.0+")) is not None,
        v080_output_tags=v080_output_tags,
        v080_code_sha256=(v080_sha if expose_v080_code_sha else None),
    )
    packs = [
        PackInventoryEntry(
            name=p["name"],
            version=p["version"],
            manifest_hash=p["manifest_hash"],
            code_sha256=p.get("code_sha256"),
            inputs=p["inputs"],
            outputs=p["outputs"],
            params=p["params"],
        )
        for p in cat
    ]
    session = NodeSession(
        node_id="node-1",
        session_id="sess-1",
        node_name="Kiri4090-test",
        ws=SimpleNamespace(send_text=AsyncMock()),
        advertised_url=None,
        gpu=GpuInfo(count=1, name="RTX4090", total_vram_gb=24.0),
        packs=packs,
        protocol_v=1,
        workspace_root=str(tmp_path / "ws"),
    )
    app.state.registry._sessions["node-1"] = session
    return session


def _wait_batch(client: TestClient, wid: str, batch_id: str, timeout_s: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        r = client.get(f"/api/workflows/{wid}/cases/batches/{batch_id}")
        assert r.status_code == 200, r.text
        data = r.json()
        states = [a["state"] for a in data["attempts"]]
        if states and all(s in ("done", "failed", "cancelled") for s in states):
            return data
        time.sleep(0.02)
    raise AssertionError(f"Batch {batch_id} timed out")


def _run_node(
    client: TestClient,
    wid: str,
    case_id: str,
    node_id: str,
    *,
    case_revision: int,
    version_id: str | None = None,
    expected_draft_updated_ts: float | None = None,
    inherit_unrun_identities_from_version_id: str | None = None,
    inherit_from_snapshot_id: str | None = None,
    preserve_unrun_sibling_identities: bool = False,
    expect_status: int = 202,
) -> dict:
    bid = str(uuid4())
    payload: dict = {"batch_id": bid, "case_revision": case_revision}
    if version_id is not None:
        payload["version_id"] = version_id
    if expected_draft_updated_ts is not None:
        payload["expected_draft_updated_ts"] = expected_draft_updated_ts
    if inherit_unrun_identities_from_version_id is not None:
        payload["inherit_unrun_identities_from_version_id"] = (
            inherit_unrun_identities_from_version_id
        )
    if inherit_from_snapshot_id is not None:
        payload["inherit_from_snapshot_id"] = inherit_from_snapshot_id
    if preserve_unrun_sibling_identities:
        payload["preserve_unrun_sibling_identities"] = True
    resp = client.post(f"/api/workflows/{wid}/cases/{case_id}/nodes/{node_id}/run", json=payload)
    assert resp.status_code == expect_status, f"status={resp.status_code} body={resp.text}"
    if expect_status != 202:
        return resp.json()
    return _wait_batch(client, wid, bid)


def _create_case_with_values(client: TestClient, wid: str, name: str, input_dir: str) -> dict:
    c = client.post(f"/api/workflows/{wid}/cases", json={"name": name, "copy_from": None}).json()
    upd = client.put(
        f"/api/workflows/{wid}/cases/{c['case_id']}/values",
        json={"revision": c["revision"], "values": {"input_dir": input_dir, "floor_fix_x": 45.0}},
    ).json()
    return {**c, "revision": upd["revision"]}


def test_retired_upstream_validated_via_same_case_code_identity_manifest_and_after_gc(
    tmp_path, monkeypatch
):
    """Same-Case completed retired 0.8.0+ node (no interface_snapshot, live only 0.9.0+)
    recovers its historical port declaration from verified code_identity.manifest.normalized,
    NEVER fakes execution.packs or mutates code_identity, and survives origin snapshot GC."""
    live_shas: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/center-two-camera", "0.2.0"): CAM_SHA,
    }
    executed: list[dict] = []
    _install_runtime_with_real_validation(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "hist_ok.sqlite")
    with TestClient(app) as client:
        _register_node(app, tmp_path, live_shas=live_shas)
        wf = client.post(
            "/api/workflows",
            json={"name": "main-canvas", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        case_a = _create_case_with_values(client, wid, "CaseA", "/data/a")

        # Run src and 86c1af8b on V_base while 0.8.0+ is still available.
        r1 = _run_node(client, wid, case_a["case_id"], "src", case_revision=case_a["revision"])
        assert r1["attempts"][0]["state"] == "done"
        base_vid = r1["attempts"][0]["version_id"]
        r2 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "86c1af8b",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r2["attempts"][0]["state"] == "done"
        snap_a0 = r2["attempts"][0]["snapshot_id"]
        det_a0 = client.get(f"/api/snapshots/{snap_a0}").json()
        pi4_job_a = next(j for j in det_a0["jobs"] if j["graph_node_id"] == "86c1af8b")

        # Retire 0.8.0+ and expose ONLY 0.9.0+ in live catalog.
        live_shas[("k4d/pi4-segment-track", "0.8.0+")] = None
        live_shas[("k4d/pi4-segment-track", "0.9.0+")] = PI4_V090_SHA
        _register_node(app, tmp_path, live_shas=live_shas)

        # Running downstream pi4-center-two-camera on base_vid MUST pass REAL validate_snapshot
        # and consume Case A's EXACT 0.8.0+ handle!
        r_cam = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4-center-two-camera",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r_cam["attempts"][0]["state"] == "done", r_cam
        assert executed[-1]["node_id"] == "pi4-center-two-camera"
        assert executed[-1]["inputs"] == {"cams": pi4_job_a["output_handles"]["tracked_segment"]}

        # Verify persisted snapshot did NOT disguise 0.8.0+ as an installed pack in execution.packs
        # and preserved exact 0.8.0+ historical code_identity.
        snap_cam = r_cam["attempts"][0]["snapshot_id"]
        snap_row = client.portal.call(lambda: app.state.workflows.get_snapshot(snap_cam))
        pack_keys_in_exec = {
            (p["name"], p["version"]) for p in (snap_row.graph.execution or {}).get("packs", [])
        }
        assert ("k4d/pi4-segment-track", "0.8.0+") not in pack_keys_in_exec
        det_cam = client.get(f"/api/snapshots/{snap_cam}").json()
        assert det_cam["code_evidence"]["86c1af8b"]["code_identity"]["sha256"] == PI4_V080_SHA

        # Pin a new version adding a second camera node, delete origin snapshot, and verify GC + 2nd hop!
        wf2 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "main-canvas",
                "base_updated_ts": wf["updated_ts"],
                "graph": _graph(include_cam2=True).model_dump(mode="json"),
            },
        ).json()
        r_hop2 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4-center-two-camera-2",
            case_revision=case_a["revision"],
            expected_draft_updated_ts=wf2["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
            inherit_from_snapshot_id=snap_cam,
        )
        assert r_hop2["attempts"][0]["state"] == "done", r_hop2
        v2 = r_hop2["attempts"][0]["version_id"]
        snap_v2 = r_hop2["attempts"][0]["snapshot_id"]
        del_r = client.delete(f"/api/snapshots/{snap_cam}")
        assert del_r.status_code == 200 and del_r.json()["jobs_removed"] == 0

        # Re-run pi4-center-two-camera on v2 even after origin snapshot deletion -> STILL passes!
        r_post_gc = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4-center-two-camera",
            case_revision=case_a["revision"],
            version_id=v2,
        )
        assert r_post_gc["attempts"][0]["state"] == "done", r_post_gc
        assert executed[-1]["inputs"] == {"cams": pi4_job_a["output_handles"]["tracked_segment"]}
        assert snap_v2 != r_post_gc["attempts"][0]["snapshot_id"]

        # Actually running retired 86c1af8b itself (single-node & whole-graph) MUST stay fail-closed!
        r_rerun = _run_node(
            client,
            wid,
            case_a["case_id"],
            "86c1af8b",
            case_revision=case_a["revision"],
            version_id=v2,
        )
        assert r_rerun["attempts"][0]["state"] == "failed"
        for wg_mode in ("full", "incremental"):
            wg_bid = str(uuid4())
            resp = client.post(
                f"/api/workflows/{wid}/cases/batches",
                json={
                    "batch_id": wg_bid,
                    "version_id": v2,
                    "case_ids": [case_a["case_id"]],
                    "mode": wg_mode,
                },
            )
            assert resp.status_code == 202
            wg = _wait_batch(client, wid, wg_bid)
            assert wg["attempts"][0]["state"] == "failed"


def test_reliable_interface_snapshot_works_and_tampered_or_missing_declaration_fails_closed(
    tmp_path, monkeypatch
):
    """(1) Reliable checksummed interface_snapshot works when job_code_identities has only sha256;
    (2) Missing historical declaration NEVER guesses from live 0.9.0+ and reports an explicit error;
    (3) Tampered manifest.sha256 or mismatched/missing job_code_identities fails closed."""
    # --- Subtest 1: Reliable interface_snapshot ---
    live_shas: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/center-two-camera", "0.2.0"): CAM_SHA,
    }
    executed: list[dict] = []
    _install_runtime_with_real_validation(
        monkeypatch,
        live_shas,
        executed,
        include_manifest_in_code_identity=False,
        store_manifest_in_job_jci=False,
    )
    app = create_app(db_path=tmp_path / "iface_snap.sqlite")
    with TestClient(app) as client:
        _register_node(app, tmp_path, live_shas=live_shas)
        wf = client.post(
            "/api/workflows",
            json={
                "name": "iface-snap",
                "graph": _graph(pi4_interface_snapshot=_make_interface_snapshot()).model_dump(
                    mode="json"
                ),
            },
        ).json()
        wid = wf["workflow_id"]
        case_a = _create_case_with_values(client, wid, "CaseA", "/data/a")
        r1 = _run_node(client, wid, case_a["case_id"], "src", case_revision=case_a["revision"])
        base_vid = r1["attempts"][0]["version_id"]
        r2 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "86c1af8b",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r2["attempts"][0]["state"] == "done"

        live_shas[("k4d/pi4-segment-track", "0.8.0+")] = None
        live_shas[("k4d/pi4-segment-track", "0.9.0+")] = PI4_V090_SHA
        _register_node(app, tmp_path, live_shas=live_shas)

        r_cam = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4-center-two-camera",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r_cam["attempts"][0]["state"] == "done", r_cam

    # --- Subtest 2: NO manifest.normalized & NO interface_snapshot (even though live 0.9.0+ exists!) ---
    live_shas2: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/center-two-camera", "0.2.0"): CAM_SHA,
    }
    executed2: list[dict] = []
    _install_runtime_with_real_validation(
        monkeypatch,
        live_shas2,
        executed2,
        include_manifest_in_code_identity=False,
        store_manifest_in_job_jci=False,
    )
    app2 = create_app(db_path=tmp_path / "no_decl.sqlite")
    with TestClient(app2) as client:
        _register_node(app2, tmp_path, live_shas=live_shas2)
        wf = client.post(
            "/api/workflows",
            json={"name": "no-decl", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        case_a = _create_case_with_values(client, wid, "CaseA", "/data/a")
        r1 = _run_node(client, wid, case_a["case_id"], "src", case_revision=case_a["revision"])
        base_vid = r1["attempts"][0]["version_id"]
        r2 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "86c1af8b",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r2["attempts"][0]["state"] == "done"

        live_shas2[("k4d/pi4-segment-track", "0.8.0+")] = None
        live_shas2[("k4d/pi4-segment-track", "0.9.0+")] = PI4_V090_SHA
        _register_node(app2, tmp_path, live_shas=live_shas2)

        r_fail = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4-center-two-camera",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r_fail["attempts"][0]["state"] == "failed"
        err = r_fail["attempts"][0]["error"] or ""
        assert "缺少当前 Case 可验证的历史接口声明" in err
        assert "required input 'cams' is not connected" not in err

    # --- Subtest 3: Tampered manifest.sha256 -> fails closed ---
    live_shas3: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/center-two-camera", "0.2.0"): CAM_SHA,
    }
    executed3: list[dict] = []
    _install_runtime_with_real_validation(
        monkeypatch, live_shas3, executed3, tamper_manifest_sha=True
    )
    app3 = create_app(db_path=tmp_path / "tampered.sqlite")
    with TestClient(app3) as client:
        _register_node(app3, tmp_path, live_shas=live_shas3)
        wf = client.post(
            "/api/workflows",
            json={"name": "tampered", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        case_a = _create_case_with_values(client, wid, "CaseA", "/data/a")
        r1 = _run_node(client, wid, case_a["case_id"], "src", case_revision=case_a["revision"])
        base_vid = r1["attempts"][0]["version_id"]
        r2 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "86c1af8b",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r2["attempts"][0]["state"] == "done"

        live_shas3[("k4d/pi4-segment-track", "0.8.0+")] = None
        live_shas3[("k4d/pi4-segment-track", "0.9.0+")] = PI4_V090_SHA
        _register_node(app3, tmp_path, live_shas=live_shas3)

        r_fail = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4-center-two-camera",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r_fail["attempts"][0]["state"] == "failed"
        assert "缺少当前 Case 可验证的历史接口声明" in (r_fail["attempts"][0]["error"] or "")


def test_cross_case_archived_deleted_invalidated_and_same_pack_unrun_node_isolation(
    tmp_path, monkeypatch
):
    """Ensure historical interface recovery is strictly scoped to the triggering Case's
    own verified retained node (never borrowed from Case A, archived Case, invalidated Case,
    deleted handle, missing job_code_identities, or another node of the same retired pack)."""
    live_shas: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/center-two-camera", "0.2.0"): CAM_SHA,
    }
    executed: list[dict] = []
    _install_runtime_with_real_validation(monkeypatch, live_shas, executed)

    app = create_app(db_path=tmp_path / "isolation.sqlite")
    with TestClient(app) as client:
        _register_node(app, tmp_path, live_shas=live_shas)
        wf = client.post(
            "/api/workflows",
            json={
                "name": "iso",
                "graph": _graph(include_unrun_pi4=True).model_dump(mode="json"),
            },
        ).json()
        wid = wf["workflow_id"]
        case_a = _create_case_with_values(client, wid, "CaseA_done", "/data/a")
        case_b = _create_case_with_values(client, wid, "CaseB_unrun", "/data/b")
        case_c = _create_case_with_values(client, wid, "CaseC_del_jci", "/data/c")
        case_d = _create_case_with_values(client, wid, "CaseD_archived", "/data/d")

        # Case A, C, D complete src + 86c1af8b; Case B completes ONLY src.
        base_vid = None
        snaps = {}
        for c, nids in (
            (case_a, ("src", "86c1af8b")),
            (case_b, ("src",)),
            (case_c, ("src", "86c1af8b")),
            (case_d, ("src", "86c1af8b")),
        ):
            for nid in nids:
                r = _run_node(
                    client, wid, c["case_id"], nid, case_revision=c["revision"], version_id=base_vid
                )
                assert r["attempts"][0]["state"] == "done"
                base_vid = r["attempts"][0]["version_id"]
                snaps[c["case_id"]] = r["attempts"][0]["snapshot_id"]

        # Delete job_code_identities for Case C's 86c1af8b job; archive Case D.
        det_c = client.get(f"/api/snapshots/{snaps[case_c['case_id']]}").json()
        pi4_c_jid = next(j["job_id"] for j in det_c["jobs"] if j["graph_node_id"] == "86c1af8b")

        async def _del_jci_c(conn):
            await conn.execute("DELETE FROM job_code_identities WHERE job_id=?", (pi4_c_jid,))

        client.portal.call(lambda: app.state.db.write(_del_jci_c))
        assert client.delete(f"/api/workflows/{wid}/cases/{case_d['case_id']}").status_code == 200

        # Retire 0.8.0+, leave only 0.9.0+ live.
        live_shas[("k4d/pi4-segment-track", "0.8.0+")] = None
        live_shas[("k4d/pi4-segment-track", "0.9.0+")] = PI4_V090_SHA
        _register_node(app, tmp_path, live_shas=live_shas)

        # (1) Case B (never ran 86c1af8b) CANNOT borrow Case A's historical declaration!
        rb = _run_node(
            client,
            wid,
            case_b["case_id"],
            "pi4-center-two-camera",
            case_revision=case_b["revision"],
            version_id=base_vid,
        )
        assert rb["attempts"][0]["state"] == "failed"
        assert "缺少当前 Case 可验证的历史接口声明" in (rb["attempts"][0]["error"] or "")

        # (2) Case C (missing job_code_identities) fails closed!
        rc = _run_node(
            client,
            wid,
            case_c["case_id"],
            "pi4-center-two-camera",
            case_revision=case_c["revision"],
            version_id=base_vid,
        )
        assert rc["attempts"][0]["state"] == "failed"
        assert "缺少当前 Case 可验证的历史接口声明" in (rc["attempts"][0]["error"] or "")

        # (3) Archived Case D cannot run (409).
        _run_node(
            client,
            wid,
            case_d["case_id"],
            "pi4-center-two-camera",
            case_revision=case_d["revision"],
            version_id=base_vid,
            expect_status=409,
        )

        # (4) Case A changes floor_fix_x (invalidates 86c1af8b) -> cannot use historical declaration!
        upd_a = client.put(
            f"/api/workflows/{wid}/cases/{case_a['case_id']}/values",
            json={
                "revision": case_a["revision"],
                "values": {"input_dir": "/data/a", "floor_fix_x": 99.0},
            },
        ).json()
        ra_inval = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4-center-two-camera",
            case_revision=upd_a["revision"],
            version_id=base_vid,
        )
        assert ra_inval["attempts"][0]["state"] == "failed"
        assert "缺少当前 Case 可验证的历史接口声明" in (ra_inval["attempts"][0]["error"] or "")

        # (5) Restore Case A's floor_fix_x=45.0, wire a new camera to UNRUN `pi4_unrun` (same 0.8.0+ pack!):
        # `86c1af8b` is retained in Case A, `pi4_unrun` is NOT -> pinning rejects 409 with zero new versions,
        # and even direct validate_snapshot with historical_node_packs={"86c1af8b": ...} rejects `pi4_unrun`!
        upd_a2 = client.put(
            f"/api/workflows/{wid}/cases/{case_a['case_id']}/values",
            json={
                "revision": upd_a["revision"],
                "values": {"input_dir": "/data/a", "floor_fix_x": 45.0},
            },
        ).json()
        wf2 = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "iso",
                "base_updated_ts": wf["updated_ts"],
                "graph": _graph(include_unrun_pi4=True, cam_source_id="pi4_unrun").model_dump(
                    mode="json"
                ),
            },
        ).json()
        vers_before = {
            v["version_id"]
            for v in client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()["versions"]
        }
        _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4-center-two-camera",
            case_revision=upd_a2["revision"],
            expected_draft_updated_ts=wf2["updated_ts"],
            inherit_unrun_identities_from_version_id=base_vid,
            expect_status=409,
        )
        vers_after = {
            v["version_id"]
            for v in client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()["versions"]
        }
        assert vers_after == vers_before


def test_incompatible_historical_port_missing_edge_portal_and_whole_graph_semantics(
    tmp_path, monkeypatch
):
    """Verify: (1) incompatible historical output tag rejected; (2) missing historical output port
    rejected; (3) truly unconnected required input still reports 'is not connected'; (4) portal
    pass-through resolves verified historical port types; (5) whole-graph target_node_id=None
    ignores historical_node_packs and keeps original semantics."""
    # --- (1) Incompatible historical output tag (["video"] vs ["colmap4d"]) ---
    live_shas: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/center-two-camera", "0.2.0"): CAM_SHA,
    }
    executed: list[dict] = []
    _install_runtime_with_real_validation(
        monkeypatch,
        live_shas,
        executed,
        pi4_v080_manifest=_pi4_v080_normalized_manifest(output_tags=["video"]),
    )
    app = create_app(db_path=tmp_path / "bad_tag.sqlite")
    with TestClient(app) as client:
        _register_node(app, tmp_path, live_shas=live_shas)
        wf = client.post(
            "/api/workflows",
            json={"name": "bad-tag", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        case_a = _create_case_with_values(client, wid, "CaseA", "/data/a")
        r1 = _run_node(client, wid, case_a["case_id"], "src", case_revision=case_a["revision"])
        base_vid = r1["attempts"][0]["version_id"]
        r2 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "86c1af8b",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r2["attempts"][0]["state"] == "done"

        live_shas[("k4d/pi4-segment-track", "0.8.0+")] = None
        live_shas[("k4d/pi4-segment-track", "0.9.0+")] = PI4_V090_SHA
        _register_node(app, tmp_path, live_shas=live_shas)

        r_bad = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4-center-two-camera",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r_bad["attempts"][0]["state"] == "failed"
        assert "tag mismatch" in (r_bad["attempts"][0]["error"] or "")

    # --- (2) Portal pass-through with valid historical manifest.normalized ---
    live_shas_p: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/center-two-camera", "0.2.0"): CAM_SHA,
    }
    executed_p: list[dict] = []
    _install_runtime_with_real_validation(monkeypatch, live_shas_p, executed_p)
    app_p = create_app(db_path=tmp_path / "portal.sqlite")
    with TestClient(app_p) as client:
        _register_node(app_p, tmp_path, live_shas=live_shas_p)
        wf = client.post(
            "/api/workflows",
            json={"name": "portal", "graph": _graph(via_portal=True).model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        case_a = _create_case_with_values(client, wid, "CaseA", "/data/a")
        r1 = _run_node(client, wid, case_a["case_id"], "src", case_revision=case_a["revision"])
        base_vid = r1["attempts"][0]["version_id"]
        r2 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "86c1af8b",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r2["attempts"][0]["state"] == "done"

        live_shas_p[("k4d/pi4-segment-track", "0.8.0+")] = None
        live_shas_p[("k4d/pi4-segment-track", "0.9.0+")] = PI4_V090_SHA
        _register_node(app_p, tmp_path, live_shas=live_shas_p)

        r_cam = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4-center-two-camera",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r_cam["attempts"][0]["state"] == "done", r_cam

    # --- (3) Direct validate_snapshot invariants ---
    live_packs = packs_by_key_from_catalog(_catalog(include_v080=False, include_v090=True))
    offered = {
        "node-1": {
            (p["name"], p["version"]) for p in _catalog(include_v080=False, include_v090=True)
        }
    }
    hist_handle = pack_handle_from_declaration(_pi4_v080_normalized_manifest())
    assert hist_handle is not None

    # 3a) Whole-graph (target_node_id=None) MUST ignore historical_node_packs and reject retired 86c1af8b.
    g_full = _graph()
    whole_issues = validate_snapshot(
        g_full,
        packs_by_key=live_packs,
        online_node_ids={"node-1"},
        packs_offered_by_node=offered,
        target_node_id=None,
        historical_node_packs={"86c1af8b": hist_handle},
    )
    assert any(
        i.where == "node:86c1af8b" and "no online node offers pack" in i.message
        for i in whole_issues
    )

    # 3b) Target = retired 86c1af8b itself MUST ignore historical_node_packs (excluded_node_id) and reject!
    self_issues = validate_snapshot(
        g_full,
        packs_by_key=live_packs,
        online_node_ids={"node-1"},
        packs_offered_by_node=offered,
        target_node_id="86c1af8b",
        historical_node_packs={"86c1af8b": hist_handle},
    )
    assert any(
        i.where == "node:86c1af8b" and "no online node offers pack" in i.message
        for i in self_issues
    )

    # 3c) Same-pack unrun node `pi4_unrun` CANNOT borrow `86c1af8b`'s node-scoped PackHandle!
    g_unrun = _graph(include_unrun_pi4=True, cam_source_id="pi4_unrun")
    unrun_issues = validate_snapshot(
        g_unrun,
        packs_by_key=live_packs,
        online_node_ids={"node-1"},
        packs_offered_by_node=offered,
        target_node_id="pi4-center-two-camera",
        historical_node_packs={"86c1af8b": hist_handle},
    )
    assert any(
        i.where == "edge:e-pi4-seg-to-center2c"
        and "缺少当前 Case 可验证的历史接口声明" in i.message
        for i in unrun_issues
    )

    # 3d) Missing historical output port rejected explicitly.
    wrong_port_handle = pack_handle_from_declaration(
        _pi4_v080_normalized_manifest(output_port="other_port")
    )
    assert wrong_port_handle is not None
    port_issues = validate_snapshot(
        g_full,
        packs_by_key=live_packs,
        online_node_ids={"node-1"},
        packs_offered_by_node=offered,
        target_node_id="pi4-center-two-camera",
        historical_node_packs={"86c1af8b": wrong_port_handle},
    )
    assert any("has no output port 'tracked_segment'" in i.message for i in port_issues)

    # 3e) Truly missing edge STILL reports `required input 'cams' is not connected`.
    g_disconnected = _graph(connect_cam=False)
    disc_issues = validate_snapshot(
        g_disconnected,
        packs_by_key=live_packs,
        online_node_ids={"node-1"},
        packs_offered_by_node=offered,
        target_node_id="pi4-center-two-camera",
        historical_node_packs={"86c1af8b": hist_handle},
    )
    assert any(
        i.where == "node:pi4-center-two-camera"
        and "required input 'cams' is not connected" in i.message
        for i in disc_issues
    )


def test_interface_snapshot_binding_no_fallthrough_and_required_manifest_sha256():
    """Regression for Review Defects 1 & 2 (Counterexamples 3a, 3b, 3c):
    - 3a: interface_snapshot MUST be frozen on definition_node AND cryptographically bound
      to job_sha via contract['code_sha256'] == job_sha; draft node.interface_snapshot,
      missing code_sha256, and mismatched code_sha256 are all rejected.
    - 3b: tampered job_record.manifest.sha256 (or def_ci.manifest.sha256) MUST fail closed
      immediately without falling through to def_ci or interface_snapshot.
    - 3c: missing / null / empty manifest.sha256 MUST be rejected fail-closed."""
    base_node = GraphNode(
        id="86c1af8b",
        kind="algorithm",
        algorithm_name="k4d/pi4-segment-track",
        algorithm_version="0.8.0+",
        assigned_node_id="node-1",
    )
    job_sha_only = json.dumps(
        {
            "format": "hololab-code-identity/v1",
            "sha256": PI4_V080_SHA,
            "source": "k4d/pi4-segment-track@0.8.0+",
        }
    )

    # 3a-1: Mutable draft node.interface_snapshot (even with matching code_sha256) MUST be ignored
    #       when definition_node has no frozen interface_snapshot.
    draft_with_snap = base_node.model_copy(
        update={"interface_snapshot": _make_interface_snapshot(code_sha256=PI4_V080_SHA)}
    )
    assert resolve_verified_historical_pack_handle(
        draft_with_snap,
        definition_node=base_node,
        job_code_identity_json=job_sha_only,
    ) == ("absent", None)
    assert (
        extract_verified_historical_pack_handle(
            draft_with_snap,
            definition_node=None,
            job_code_identity_json=job_sha_only,
        )
        is None
    )

    # 3a-2: Frozen definition_node.interface_snapshot with mismatched code_sha256 -> invalid/None.
    def_wrong_sha = base_node.model_copy(
        update={"interface_snapshot": _make_interface_snapshot(code_sha256="d" * 64)}
    )
    assert resolve_verified_historical_pack_handle(
        base_node,
        definition_node=def_wrong_sha,
        job_code_identity_json=job_sha_only,
    ) == ("invalid", None)

    # 3a-3: Frozen definition_node.interface_snapshot with omitted code_sha256 -> absent/None.
    def_no_sha = base_node.model_copy(
        update={"interface_snapshot": _make_interface_snapshot(code_sha256=None)}
    )
    assert resolve_verified_historical_pack_handle(
        base_node,
        definition_node=def_no_sha,
        job_code_identity_json=job_sha_only,
    ) == ("absent", None)

    # 3a-4: Frozen definition_node.interface_snapshot with matching code_sha256 == job_sha -> ok!
    def_bound_snap = base_node.model_copy(
        update={"interface_snapshot": _make_interface_snapshot(code_sha256=PI4_V080_SHA)}
    )
    status_ok, handle_ok = resolve_verified_historical_pack_handle(
        base_node,
        definition_node=def_bound_snap,
        job_code_identity_json=job_sha_only,
    )
    assert status_ok == "ok" and handle_ok is not None
    assert handle_ok.outputs["tracked_segment"].tags == ("colmap4d",)

    # 3b-1: Tampered job_record.manifest.sha256 MUST fail closed immediately — NEVER fall through
    #       to valid def_ci.manifest OR valid code_sha256-bound definition_node.interface_snapshot!
    tampered_job_jci = json.dumps(
        _make_code_identity(
            PI4_V080_SHA,
            name="k4d/pi4-segment-track",
            version="0.8.0+",
            normalized_manifest=_pi4_v080_normalized_manifest(output_tags=["video"]),
            tamper_manifest_sha=True,
        )
    )
    def_with_valid_ci_and_snap = base_node.model_copy(
        update={
            "code_identity": _make_code_identity(
                PI4_V080_SHA,
                name="k4d/pi4-segment-track",
                version="0.8.0+",
                normalized_manifest=_pi4_v080_normalized_manifest(output_tags=["colmap4d"]),
            ),
            "interface_snapshot": _make_interface_snapshot(code_sha256=PI4_V080_SHA),
        }
    )
    assert resolve_verified_historical_pack_handle(
        draft_with_snap,
        definition_node=def_with_valid_ci_and_snap,
        job_code_identity_json=tampered_job_jci,
    ) == ("invalid", None)

    # 3b-2: Tampered def_ci.manifest.sha256 (when job_record has no manifest) MUST NOT fall through
    #       to definition_node.interface_snapshot!
    def_tampered_ci_valid_snap = base_node.model_copy(
        update={
            "code_identity": _make_code_identity(
                PI4_V080_SHA,
                name="k4d/pi4-segment-track",
                version="0.8.0+",
                normalized_manifest=_pi4_v080_normalized_manifest(output_tags=["video"]),
                tamper_manifest_sha=True,
            ),
            "interface_snapshot": _make_interface_snapshot(code_sha256=PI4_V080_SHA),
        }
    )
    assert resolve_verified_historical_pack_handle(
        base_node,
        definition_node=def_tampered_ci_valid_snap,
        job_code_identity_json=job_sha_only,
    ) == ("invalid", None)

    # 3c: Missing, null, or empty manifest.sha256 MUST fail closed (never skip integrity check!).
    for bad_manifest in (
        {"normalized": _pi4_v080_normalized_manifest()},
        {"sha256": None, "normalized": _pi4_v080_normalized_manifest()},
        {"sha256": "", "normalized": _pi4_v080_normalized_manifest()},
    ):
        missing_sha_jci = json.dumps(
            {
                "format": "hololab-code-identity/v1",
                "sha256": PI4_V080_SHA,
                "source": "k4d/pi4-segment-track@0.8.0+",
                "manifest": bad_manifest,
            }
        )
        assert resolve_verified_historical_pack_handle(
            base_node,
            definition_node=def_bound_snap,
            job_code_identity_json=missing_sha_jci,
        ) == ("invalid", None)


def test_same_version_drifted_online_pack_prefers_verified_historical_interface_and_blocks_unverified(
    tmp_path, monkeypatch
):
    """Regression for Review Defect 3 (Counterexample 2b + E2E drifted online `+` pack):
    1. Direct unit check: verified per-node historical PackHandle overrides same-name/version live
       pack in port_view() and validate_snapshot(), preventing false-pass and false-block.
    2. E2E false-pass prevention: historical 0.8.0+ produced ['video'], live 0.8.0+ drifted in-place
       to ['colmap4d'] -> downstream colmap4d target MUST be rejected (tag mismatch).
    3. E2E false-block prevention: historical 0.8.0+ produced ['colmap4d'], live 0.8.0+ drifted in-place
       to ['video'] -> downstream colmap4d target MUST succeed using historical ['colmap4d'].
    4. E2E fail-closed on drifted online pack without verified historical manifest (or with tampered
       manifest) -> blocked_live_nodes blocks fallback to drifted/untrusted live pack."""
    # --- 1. Direct unit check (Counterexample 2b) ---
    live_drifted_packs = packs_by_key_from_catalog(
        _catalog(include_v080=True, v080_output_tags=["colmap4d"])
    )
    h_video = pack_handle_from_declaration(_pi4_v080_normalized_manifest(output_tags=["video"]))
    assert h_video is not None
    u2 = GraphNode(
        id="86c1af8b",
        kind="algorithm",
        algorithm_name="k4d/pi4-segment-track",
        algorithm_version="0.8.0+",
        assigned_node_id="node-1",
    )
    idx_drifted = _NodeScopedPackIndex(
        live_drifted_packs,
        {"86c1af8b": h_video},
        excluded_node_id="pi4-center-two-camera",
    )
    pv = port_view(u2, idx_drifted)
    assert pv is not None
    assert pv.outputs["tracked_segment"].tags == ("video",)

    offered_v080 = {"node-1": {(p["name"], p["version"]) for p in _catalog(include_v080=True)}}
    drift_issues = validate_snapshot(
        _graph(),
        packs_by_key=live_drifted_packs,
        online_node_ids={"node-1"},
        packs_offered_by_node=offered_v080,
        target_node_id="pi4-center-two-camera",
        historical_node_packs={"86c1af8b": h_video},
    )
    assert any("tag mismatch" in i.message for i in drift_issues)

    # Blocked live node returns None from port_view and fails closed in validate_snapshot.
    idx_blocked = _NodeScopedPackIndex(
        live_drifted_packs,
        {},
        excluded_node_id="pi4-center-two-camera",
        blocked_node_ids={"86c1af8b"},
    )
    assert port_view(u2, idx_blocked) is None
    blocked_issues = validate_snapshot(
        _graph(),
        packs_by_key=live_drifted_packs,
        online_node_ids={"node-1"},
        packs_offered_by_node=offered_v080,
        target_node_id="pi4-center-two-camera",
        blocked_live_nodes={"86c1af8b"},
    )
    assert any(
        i.where == "edge:e-pi4-seg-to-center2c"
        and "缺少当前 Case 可验证的历史接口声明" in i.message
        for i in blocked_issues
    )

    # --- 2. E2E false-pass prevention: historical=['video'], drifted live 0.8.0+=['colmap4d'] ---
    live_shas_a: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/center-two-camera", "0.2.0"): CAM_SHA,
    }
    live_tags_a: list[list[str] | None] = [["video"]]
    executed_a: list[dict] = []
    _install_runtime_with_real_validation(
        monkeypatch,
        live_shas_a,
        executed_a,
        pi4_v080_manifest=_pi4_v080_normalized_manifest(output_tags=["video"]),
        live_v080_output_tags_ref=live_tags_a,
    )
    app_a = create_app(db_path=tmp_path / "drift_false_pass.sqlite")
    with TestClient(app_a) as client:
        _register_node(app_a, tmp_path, live_shas=live_shas_a, v080_output_tags=["video"])
        wf = client.post(
            "/api/workflows",
            json={"name": "drift-a", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        case_a = _create_case_with_values(client, wid, "CaseA", "/data/a")
        r1 = _run_node(client, wid, case_a["case_id"], "src", case_revision=case_a["revision"])
        base_vid = r1["attempts"][0]["version_id"]
        r2 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "86c1af8b",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r2["attempts"][0]["state"] == "done"

        # Same-name/version 0.8.0+ drifts in-place to output ['colmap4d'] (even with code_sha256=None!).
        live_shas_a[("k4d/pi4-segment-track", "0.8.0+")] = PI4_V080_DRIFTED_SHA
        live_tags_a[0] = ["colmap4d"]
        _register_node(app_a, tmp_path, live_shas=live_shas_a, v080_output_tags=["colmap4d"])

        r_cam = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4-center-two-camera",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r_cam["attempts"][0]["state"] == "failed"
        assert "tag mismatch" in (r_cam["attempts"][0]["error"] or "")

    # --- 3. E2E false-block prevention: historical=['colmap4d'], drifted live 0.8.0+=['video'] ---
    live_shas_b: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/center-two-camera", "0.2.0"): CAM_SHA,
    }
    live_tags_b: list[list[str] | None] = [["colmap4d"]]
    executed_b: list[dict] = []
    _install_runtime_with_real_validation(
        monkeypatch,
        live_shas_b,
        executed_b,
        pi4_v080_manifest=_pi4_v080_normalized_manifest(output_tags=["colmap4d"]),
        live_v080_output_tags_ref=live_tags_b,
    )
    app_b = create_app(db_path=tmp_path / "drift_false_block.sqlite")
    with TestClient(app_b) as client:
        _register_node(app_b, tmp_path, live_shas=live_shas_b, v080_output_tags=["colmap4d"])
        wf = client.post(
            "/api/workflows",
            json={"name": "drift-b", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        case_a = _create_case_with_values(client, wid, "CaseA", "/data/a")
        r1 = _run_node(client, wid, case_a["case_id"], "src", case_revision=case_a["revision"])
        base_vid = r1["attempts"][0]["version_id"]
        r2 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "86c1af8b",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r2["attempts"][0]["state"] == "done"

        # Live 0.8.0+ drifts in-place to output ['video'].
        live_shas_b[("k4d/pi4-segment-track", "0.8.0+")] = PI4_V080_DRIFTED_SHA
        live_tags_b[0] = ["video"]
        _register_node(app_b, tmp_path, live_shas=live_shas_b, v080_output_tags=["video"])

        r_cam = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4-center-two-camera",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r_cam["attempts"][0]["state"] == "done", r_cam

    # --- 4. E2E drifted online 0.8.0+ with NO manifest -> fail-closed via blocked_live_nodes ---
    live_shas_c: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/center-two-camera", "0.2.0"): CAM_SHA,
    }
    executed_c: list[dict] = []
    _install_runtime_with_real_validation(
        monkeypatch,
        live_shas_c,
        executed_c,
        include_manifest_in_code_identity=False,
        store_manifest_in_job_jci=False,
        expose_v080_code_sha=True,
    )
    app_c = create_app(db_path=tmp_path / "drift_no_manifest.sqlite")
    with TestClient(app_c) as client:
        _register_node(app_c, tmp_path, live_shas=live_shas_c, expose_v080_code_sha=True)
        wf = client.post(
            "/api/workflows",
            json={"name": "drift-c", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        case_a = _create_case_with_values(client, wid, "CaseA", "/data/a")
        r1 = _run_node(client, wid, case_a["case_id"], "src", case_revision=case_a["revision"])
        base_vid = r1["attempts"][0]["version_id"]
        r2 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "86c1af8b",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r2["attempts"][0]["state"] == "done"

        live_shas_c[("k4d/pi4-segment-track", "0.8.0+")] = PI4_V080_DRIFTED_SHA
        _register_node(app_c, tmp_path, live_shas=live_shas_c, expose_v080_code_sha=True)

        r_fail = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4-center-two-camera",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r_fail["attempts"][0]["state"] == "failed"
        assert "缺少当前 Case 可验证的历史接口声明" in (r_fail["attempts"][0]["error"] or "")

    # --- 5. E2E tampered manifest while 0.8.0+ is STILL online -> fail-closed (no live fallback!) ---
    live_shas_d: dict[tuple[str, str], str | None] = {
        ("k4d/rig-capture-source", "0.2.0"): SRC_SHA,
        ("k4d/pi4-segment-track", "0.8.0+"): PI4_V080_SHA,
        ("k4d/center-two-camera", "0.2.0"): CAM_SHA,
    }
    executed_d: list[dict] = []
    _install_runtime_with_real_validation(
        monkeypatch,
        live_shas_d,
        executed_d,
        tamper_manifest_sha=True,
    )
    app_d = create_app(db_path=tmp_path / "tampered_online.sqlite")
    with TestClient(app_d) as client:
        _register_node(app_d, tmp_path, live_shas=live_shas_d)
        wf = client.post(
            "/api/workflows",
            json={"name": "tampered-online", "graph": _graph().model_dump(mode="json")},
        ).json()
        wid = wf["workflow_id"]
        case_a = _create_case_with_values(client, wid, "CaseA", "/data/a")
        r1 = _run_node(client, wid, case_a["case_id"], "src", case_revision=case_a["revision"])
        base_vid = r1["attempts"][0]["version_id"]
        r2 = _run_node(
            client,
            wid,
            case_a["case_id"],
            "86c1af8b",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r2["attempts"][0]["state"] == "done"

        r_fail = _run_node(
            client,
            wid,
            case_a["case_id"],
            "pi4-center-two-camera",
            case_revision=case_a["revision"],
            version_id=base_vid,
        )
        assert r_fail["attempts"][0]["state"] == "failed"
        assert "缺少当前 Case 可验证的历史接口声明" in (r_fail["attempts"][0]["error"] or "")


def test_pack_handle_from_declaration_rejects_malformed_declarations_without_raising():
    """Regression for Review Defect 4 (all Counterexample 4 cases):
    malformed declarations MUST return None cleanly with zero uncaught exceptions
    and zero bare-string character splitting."""
    malformed_cases = [
        # inputs.x.any_of = 123 (previously TypeError)
        {"inputs": {"x": {"any_of": 123}}, "outputs": {"y": {"tags": ["colmap4d"]}}},
        # outputs.y.dim_labels_drop_outer = "bad" (previously ValueError)
        {
            "inputs": {},
            "outputs": {"y": {"tags": ["colmap4d"], "dim_labels_drop_outer": "bad"}},
        },
        # dim_labels_drop_outer = True / -1
        {
            "inputs": {},
            "outputs": {"y": {"tags": ["colmap4d"], "dim_labels_drop_outer": True}},
        },
        {
            "inputs": {},
            "outputs": {"y": {"tags": ["colmap4d"], "dim_labels_drop_outer": -1}},
        },
        # params = ["not_a_dict"] (previously AttributeError)
        {
            "inputs": {},
            "outputs": {"y": {"tags": ["colmap4d"]}},
            "params": ["not_a_dict"],
        },
        # inputs.x.any_of = [{"tags": "colmap4d"}] (previously char-split!)
        {
            "inputs": {"x": {"any_of": [{"tags": "colmap4d"}]}},
            "outputs": {"y": {"tags": ["colmap4d"]}},
        },
        # outputs.y.dim_labels = "frames" (previously char-split!)
        {
            "inputs": {},
            "outputs": {"y": {"tags": ["colmap4d"], "dim_labels": "frames"}},
        },
        # inputs.x.dim_labels = "frames" / inputs.x.tags = "colmap4d"
        {
            "inputs": {"x": {"tags": ["colmap4d"], "dim_labels": "frames"}},
            "outputs": {"y": {"tags": ["colmap4d"]}},
        },
        {
            "inputs": {"x": {"tags": "colmap4d"}},
            "outputs": {"y": {"tags": ["colmap4d"]}},
        },
        # outputs.y = {} (neither tags nor tags_from)
        {"inputs": {}, "outputs": {"y": {}}},
        # outputs.y with unknown tags_from input
        {"inputs": {}, "outputs": {"y": {"tags_from": "missing_in"}}},
        # inputs.x = {} (neither tags nor any_of)
        {"inputs": {"x": {}}, "outputs": {"y": {"tags": ["colmap4d"]}}},
        # inputs.x mixing top-level tags with any_of
        {
            "inputs": {"x": {"tags": ["a"], "any_of": [{"tags": ["b"]}]}},
            "outputs": {"y": {"tags": ["colmap4d"]}},
        },
        # invalid storage / arrayable / variant types
        {
            "inputs": {"x": {"tags": ["a"], "storage": "invalid"}},
            "outputs": {"y": {"tags": ["colmap4d"]}},
        },
        {"arrayable": "yes", "inputs": {}, "outputs": {"y": {"tags": ["colmap4d"]}}},
        {
            "inputs": {"x": {"any_of": ["not_a_dict"]}},
            "outputs": {"y": {"tags": ["colmap4d"]}},
        },
        {
            "inputs": {"x": {"any_of": [{"tags": ["colmap4d"], "dim_labels": "frames"}]}},
            "outputs": {"y": {"tags": ["colmap4d"]}},
        },
    ]
    for bad in malformed_cases:
        assert pack_handle_from_declaration(bad) is None, f"Should reject: {bad!r}"

    # Valid any_of (center-two-camera style) and valid tags_from (arrayfy style) succeed cleanly.
    valid_any_of = pack_handle_from_declaration(
        {
            "arrayable": False,
            "inputs": {
                "cams": {
                    "any_of": [{"tags": ["colmap-cams"]}, {"tags": ["colmap4d"]}],
                    "required": True,
                    "storage": "dir",
                }
            },
            "outputs": {"camera": {"tags": ["colmap-single-cam"], "storage": "file"}},
            "params": {"fov_deg": {"type": "float", "default": 60.0}},
        }
    )
    assert valid_any_of is not None
    assert valid_any_of.inputs["cams"].any_of == (
        (("colmap-cams",), False, ()),
        (("colmap4d",), False, ()),
    )

    valid_tags_from = pack_handle_from_declaration(
        {
            "inputs": {"in": {"tags": ["any"], "required": True}},
            "outputs": {"out": {"tags_from": "in", "arrayed": True, "dim_labels": ["frames"]}},
        }
    )
    assert valid_tags_from is not None
    assert valid_tags_from.outputs["out"].tags_from == "in"
    assert valid_tags_from.outputs["out"].dim_labels == ("frames",)
