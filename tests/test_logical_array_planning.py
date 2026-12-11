import pytest

from hololab.gateway.array_views import compile_array_views
from hololab.gateway.workflows import (
    GraphEdge,
    GraphNode,
    WorkflowGraph,
    packs_by_key_from_catalog,
    port_view,
    resolved_port_types,
)


def graph_fixture():
    tags = ["recording"]
    ref = "recording@1.0.0"
    hashes = {key: "0" * 64 for key in ("code_sha256", "manifest_sha256", "codec_sha256")}
    binding = {
        "type_ref": ref,
        "type_identities": {ref: hashes},
        "access": {"axis": "cam", "element": ref, "sliceable": True, "element_storage": "dir"},
    }
    packs = [
        {
            "name": "test/source",
            "version": "1.0.0",
            "inputs": {},
            "outputs": {"out": {"tags": tags}},
            "manifest_hash": "1" * 64,
            "array_outputs_by_node": {"cpu": {"out": binding}},
        },
        {
            "name": "builtin/slice",
            "version": "1.0.0",
            "inputs": {"in": {"tags": ["any"], "arrayed": True}},
            "outputs": {"out": {"tags": ["any"], "arrayed": True, "tags_from": "in"}},
            "array_operation": {"kind": "slice", "input": "in", "output": "out"},
        },
        {
            "name": "builtin/get-index",
            "version": "1.0.0",
            "inputs": {"in": {"tags": ["any"], "arrayed": True}},
            "outputs": {"out": {"tags": ["any"], "tags_from": "in"}},
            "array_operation": {"kind": "index", "input": "in", "output": "out"},
        },
    ]
    nodes = [
        GraphNode(
            id=k, algorithm_name=p["name"], algorithm_version=p["version"], assigned_node_id="cpu"
        )
        for k, p in zip(("source", "slice", "index"), packs, strict=True)
    ]
    edges = [
        GraphEdge(id=a, source=a, sourceHandle="out", target=b, targetHandle="in")
        for a, b in (("source", "slice"), ("slice", "index"))
    ]
    return WorkflowGraph(nodes=nodes, edges=edges), packs


def test_logical_array_compiles_without_materialization_or_restoration():
    graph, catalog = graph_fixture()
    result, legacy_plans = compile_array_views(graph, catalog)
    assert not legacy_plans
    assert len(result.nodes) == len(graph.nodes)
    assert not hasattr(graph.nodes[1], "logical_array")
    nodes = {n.id: n for n in result.nodes}
    packs = packs_by_key_from_catalog(catalog)
    for name in ("slice", "index"):
        node = nodes[name]
        assert node.logical_array["operation"]["kind"] == name
        assert node.logical_array["source_name"] == "test/source"
        _, outputs = resolved_port_types(node, port_view(node, packs), result, nodes, packs)
        assert outputs["out"] == {"tags": ["recording"], "arrayed": False, "dim_labels": []}


def test_logical_array_rejects_missing_peer_lock():
    graph, catalog = graph_fixture()
    graph.nodes[-1].assigned_node_id = "other"
    with pytest.raises(ValueError, match="matching source Type Pack"):
        compile_array_views(graph, catalog)
