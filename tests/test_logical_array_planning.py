import pytest

from hololab.gateway.logical_arrays import compile_logical_arrays
from hololab.gateway.workflows import (
    GraphEdge,
    GraphNode,
    WorkflowGraph,
    packs_by_key_from_catalog,
    port_view,
    resolved_port_types,
    validate_snapshot,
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
    result = compile_logical_arrays(graph, catalog)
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
        compile_logical_arrays(graph, catalog)


def test_explicit_converter_does_not_make_unlocked_scalar_an_array():
    graph, catalog = graph_fixture()
    recording = catalog[0]["outputs"]["out"]
    del catalog[0]["array_outputs_by_node"]
    converter = {
        "name": "test/materialize",
        "version": "1.0.0",
        "inputs": {"model": recording},
        "outputs": {"frames": {**recording, "arrayed": True, "dim_labels": ["frame"]}},
    }
    catalog.append(converter)
    packs = packs_by_key_from_catalog(catalog)

    def validate(graph):
        return validate_snapshot(
            compile_logical_arrays(graph, catalog),
            packs_by_key=packs,
            online_node_ids={"cpu"},
            packs_offered_by_node={"cpu": set(packs)},
        )

    assert any("cardinality mismatch" in issue.message for issue in validate(graph))
    graph.nodes.append(
        GraphNode(
            id="convert",
            algorithm_name=converter["name"],
            algorithm_version=converter["version"],
            assigned_node_id="cpu",
        )
    )
    graph.edges[0].source = "convert"
    graph.edges[0].sourceHandle = "frames"
    graph.edges.append(
        GraphEdge(
            id="materialize",
            source="source",
            sourceHandle="out",
            target="convert",
            targetHandle="model",
        )
    )
    assert not validate(graph)
    result = compile_logical_arrays(graph, catalog)
    assert result == graph
