"""Zero-execution run creation. Read paths use ordinary snapshot membership."""

import secrets
from ipaddress import ip_address

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from hololab.gateway.canvas_jobs import canvas_jobs
from hololab.gateway.preparation import digest, submitted_execution
from hololab.gateway.workflows import topological_order


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid")
    node: str
    job: str
    membership: str
    origin: str
    producer_sha: str
    target_sha: str
    inputs: dict[str, str]
    outputs: dict[str, str]
    latest_attempt: str


class AdoptRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    head: str
    draft_sha: str
    sources: list[Source] = Field(min_length=1, max_length=100)


def require_operator(request: Request):
    # The maintenance credential is supplied to the gateway by its operator.
    # No persistent grant file, browser credential or forwarded-IP trust.
    token = getattr(request.app.state, "run_maintenance_token", None)
    try:
        local = request.client and ip_address(request.client.host).is_loopback
    except ValueError:
        local = False
    if not token or not local:
        raise HTTPException(403, "Local operator required")
    if not secrets.compare_digest(
        request.headers.get("authorization", "").encode(), ("Bearer " + token).encode()
    ):
        raise HTTPException(403, "Local operator required")


def check(condition, message):
    if not condition:
        raise HTTPException(409, message)


async def adopt(app, workflow_id, request):
    state = app.state
    draft = await state.workflows.get_legacy_draft(workflow_id)
    check(
        draft and digest(draft.graph.model_dump(exclude={"execution"})) == request.draft_sha,
        "Draft changed",
    )
    specs = {s.node: s for s in request.sources}
    check(len(specs) == len(request.sources), "Duplicate node")
    check(
        await state.snapshot_jobs.get_latest_snapshot_for_workflow(workflow_id) == request.head,
        "Run head changed",
    )
    graph = await submitted_execution(app, workflow_id, draft.graph, required=set(specs))
    nodes = {n.id: n for n in graph.nodes}
    check(specs.keys() <= nodes.keys(), "Unknown slot")
    selected = {
        j["graph_node_id"]: j
        for j in await canvas_jobs(app, workflow_id, graph)
        if not j.get("parent_job_id")
    }
    catalog = {(p["name"], p["version"]): p for p in state.registry.catalog_json()}
    from hololab.constants import is_portal
    from hololab.gateway.portals import portal_virtual_links

    portal_links = portal_virtual_links(graph)
    closure = set(specs)
    for nid in reversed(topological_order(graph)):
        if nid in closure:
            closure.update(e.source for e in graph.edges if e.target == nid)
            closure.update(src_id for src_id, dst_id in portal_links if dst_id == nid)
    from hololab.gateway.workflows import packs_by_key_from_catalog, validate_snapshot

    scoped_graph = graph.model_copy(
        update={
            "nodes": [n for n in graph.nodes if n.id in closure],
            "edges": [e for e in graph.edges if e.source in closure and e.target in closure],
        }
    )
    sessions = state.registry.all_sessions()
    issues = validate_snapshot(
        scoped_graph,
        packs_by_key=packs_by_key_from_catalog(list(catalog.values())),
        online_node_ids={s.node_id for s in sessions},
        packs_offered_by_node={s.node_id: {(p.name, p.version) for p in s.packs} for s in sessions},
    )
    check(not issues, "; ".join(i.message for i in issues))
    evidence = {}
    members = {}
    handles = {}
    for nid in topological_order(graph):
        if nid not in closure:
            continue
        n = nodes[nid]
        if is_portal(n):
            continue
        if nid not in specs:
            job = selected.get(nid)
            check(job and job["state"] == "done", f"Missing effective ancestor {nid}")
        else:
            s = specs[nid]
            snapshot = await state.workflows.get_snapshot(s.membership)
            check(snapshot and snapshot.workflow_id == workflow_id, "Foreign source snapshot")
            job = next(
                (
                    j
                    for j in await state.jobs_store.list_by_snapshot(s.membership)
                    if j["job_id"] == s.job
                ),
                None,
            )
            origin = await state.jobs_store.get(s.job)
            check(
                job
                and origin
                and origin.snapshot_id == s.origin
                and job["workflow_id"] == workflow_id
                and job["graph_node_id"] == nid
                and job["algorithm_name"] == n.algorithm_name
                and job["state"] == "done"
                and not job["parent_job_id"]
                and not job["reused_from_job_id"]
                and job["node_id"] == n.assigned_node_id
                and job["params"] == n.params,
                "Source job or parameters differ",
            )
            old = catalog.get((n.algorithm_name, job["algorithm_version"]))
            new = catalog.get((n.algorithm_name, n.algorithm_version))
            code = await state.jobs_store.get_code_identity(s.job)
            check(
                old
                and new
                and code
                and code.get("sha256") == s.producer_sha == old.get("code_sha256")
                and (n.code_identity or {}).get("sha256") == new.get("code_sha256") == s.target_sha,
                "Source or target code identity differs",
            )
            for pack, expected in ((old, s.producer_sha), (new, s.target_sha)):
                locations = pack.get("locations_by_node", {}).get(n.assigned_node_id, [])
                check(
                    [loc.get("code_sha256") for loc in locations if loc.get("effective")]
                    == [expected],
                    "Assigned worker installation differs",
                )
            check(
                all(old.get(k) == new.get(k) for k in ("inputs", "outputs", "params", "arrayable"))
                and n.kind == "algorithm"
                and not n.arrayed_toggle
                and not n.port_values
                and not n.param_bindings
                and not n.local_params,
                "Adoption requires matching concrete port and parameter declarations",
            )
            source_node = next((v for v in snapshot.graph.nodes if v.id == nid), None)
            check(
                source_node
                and source_node.parallelism == n.parallelism
                and source_node.arrayed_toggle == n.arrayed_toggle
                and not source_node.port_values,
                "Execution structure changed",
            )
            edges = [e for e in graph.edges if e.target == nid]

            def wiring(es):
                return sorted((e.source, e.sourceHandle, e.targetHandle) for e in es)

            check(
                wiring(edges) == wiring([e for e in snapshot.graph.edges if e.target == nid]),
                "Source wiring changed",
            )
            actual = {e.targetHandle: handles.get(e.source, {}).get(e.sourceHandle) for e in edges}
            check(
                actual == s.inputs == job["input_handles"]
                and None not in actual.values()
                and job["output_handles"] == s.outputs
                and set(s.outputs) == set(new["outputs"]),
                "Source input or output lineage differs",
            )
            for port, hid in s.outputs.items():
                h = await state.handles.get(hid)
                check(
                    h
                    and h.deleted_ts is None
                    and h.job_id == s.job
                    and h.output_port_name == port
                    and set(h.tags) == set(new["outputs"][port]["tags"]),
                    "Output type or owner differs",
                )
            evidence[nid] = {
                "job": s.job,
                "source_snapshot": s.origin,
                "membership": s.membership,
                "producer_version": job["algorithm_version"],
                "producer_sha": s.producer_sha,
                "target_version": n.algorithm_version,
                "target_sha": s.target_sha,
                "inputs": s.inputs,
                "outputs": s.outputs,
            }
        members[nid] = job["job_id"]
        handles[nid] = job["output_handles"]
    graph.execution["result_adoption"] = {"kind": "zero_execution", "sources": evidence}
    snap = await state.workflows.create_snapshot(
        workflow_id=workflow_id,
        graph=graph,
        parent_snapshot_id=request.head,
        adopted_members=members,
        expected_attempts={s.node: s.latest_attempt for s in request.sources},
    )
    return {
        "snapshot_id": snap.snapshot_id,
        "workflow_id": workflow_id,
        "executed_jobs": 0,
        "sources": evidence,
    }
