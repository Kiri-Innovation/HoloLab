from pathlib import Path

from hololab.gateway.port_type_ir import UnionType, compatible, from_legacy, render_type
from hololab.gateway.workflows import (
    GraphNode,
    InputPortView,
    OutputPortView,
    PackHandle,
    WorkflowGraph,
    resolved_port_types,
    tags_compatible,
    validate_snapshot,
)
from hololab.manifest.schema import load_manifest

VARIANTS = (
    (("colmap4d",), False, ()),
    (("colmap-folder",), True, ("frame",)),
)


def test_manifest_accepts_complete_input_union() -> None:
    manifest, _ = load_manifest(
        Path(__file__).parent / "fixtures/integration-packs/stg/packs/stg-init/manifest.yaml"
    )
    assert [variant.tags for variant in manifest.inputs["colmap_4d"].any_of] == [
        ["colmap4d"],
        ["colmap-folder"],
    ]


def test_compatible_accepts_either_union_variant_only() -> None:
    target = UnionType(
        variants=[
            from_legacy(["colmap4d"], False, []),
            from_legacy(["colmap-folder"], True, ["frame"]),
        ]
    )
    assert compatible(from_legacy(["colmap4d"], False, []), target, tags_compatible)
    assert compatible(
        from_legacy(["colmap-folder"], True, ["group"]),
        target,
        tags_compatible,
        require_axis_label_match=False,
    )
    assert not compatible(from_legacy(["colmap-folder"], False, []), target, tags_compatible)
    assert render_type(target) == "colmap4d | arrayed[frame]<colmap-folder>"


def test_resolved_input_preserves_union_when_mapped_over_an_outer_axis() -> None:
    port = InputPortView(tags=(), required=True, arrayed=False, any_of=VARIANTS)
    pack = PackHandle(
        inputs={"colmap_4d": port},
        outputs={"out": OutputPortView(tags=("x",), arrayed=False)},
        arrayable=True,
    )
    node = GraphNode(
        id="n",
        algorithm_name="stg-init",
        algorithm_version="0.3.1",
        assigned_node_id="worker",
        arrayed_toggle=True,
    )
    graph = WorkflowGraph(nodes=[node], edges=[])
    types, _ = resolved_port_types(
        node, pack, graph, {node.id: node}, {("stg-init", "0.3.1"): pack}
    )
    assert render_type(types.inputs["colmap_4d"].views.aggregate) == (
        "arrayed<colmap4d | arrayed[frame]<colmap-folder>>"
    )
    assert render_type(types.inputs["colmap_4d"].views.invocation) == (
        "colmap4d | arrayed[frame]<colmap-folder>"
    )
    issues = validate_snapshot(
        graph,
        packs_by_key={("stg-init", "0.3.1"): pack},
        online_node_ids={"worker"},
        packs_offered_by_node={"worker": {("stg-init", "0.3.1")}},
    )
    assert not any("arrayed_toggle cannot be enabled" in issue.message for issue in issues)


def test_same_shape_union_maps_one_outer_camera_axis() -> None:
    variants = ((("colmap4d-images",), False, ()), (("colmap4d-timestamps",), False, ()))
    pack = PackHandle(
        inputs={
            "timestamps": InputPortView(tags=(), required=True, arrayed=False, any_of=variants)
        },
        outputs={},
        arrayable=True,
    )
    node = GraphNode(
        id="n",
        algorithm_name="attach",
        algorithm_version="0.2.0",
        assigned_node_id="worker",
        arrayed_toggle=True,
    )
    graph = WorkflowGraph(nodes=[node], edges=[])
    types, _ = resolved_port_types(node, pack, graph, {"n": node}, {("attach", "0.2.0"): pack})
    port = types.inputs["timestamps"]
    assert port.views.participation == "map-input"
    assert render_type(port.views.aggregate) == "arrayed<colmap4d-images | colmap4d-timestamps>"
    assert render_type(port.views.invocation) == "colmap4d-images | colmap4d-timestamps"
    issues = validate_snapshot(
        graph,
        packs_by_key={("attach", "0.2.0"): pack},
        online_node_ids={"worker"},
        packs_offered_by_node={"worker": {("attach", "0.2.0")}},
    )
    assert not any("arrayed_toggle cannot be enabled" in issue.message for issue in issues)
