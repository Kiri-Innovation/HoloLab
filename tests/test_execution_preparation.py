from copy import deepcopy

import pytest
from pydantic import HttpUrl

from hololab.gateway.preparation import changed_nodes, context_revision, resolve_recipe
from hololab.gateway.workflows import GraphNode, WorkflowGraph
from hololab.manifest.path_params import resolve_path_params
from hololab.manifest.requirements import PackageCheck, Requirements
from hololab.manifest.schema import ParamSpec


def fixture():
    g = WorkflowGraph(
        nodes=[
            GraphNode(
                id="a",
                algorithm_name="test",
                algorithm_version="1.0.0",
                params={"null": None, "empty": [], "text": ""},
            )
        ]
    )
    p = [
        {
            "name": "test",
            "version": "1.0.0",
            "params": {
                "null": {"type": "string", "default": "fallback", "optional": True},
                "empty": {"type": "array", "items": "float", "default": [1]},
                "text": {"type": "string", "default": "fallback"},
                "count": {"type": "int", "default": 12},
                "path": {"type": "path", "default": "/data"},
            },
        }
    ]
    return g, p


def test_resolution_is_pure_and_preserves_explicit_values():
    g, packs = fixture()
    original = deepcopy(g)
    a = resolve_recipe(g, packs)
    assert a == resolve_recipe(g, packs)
    assert g == original
    assert a.nodes[0].params == {
        "null": None,
        "empty": [],
        "text": "",
        "count": 12,
        "path": "/data",
    }
    assert a.execution["environment_params"] == {"a": ["path"]}
    frozen = a.model_dump_json()
    g.nodes[0].params["count"] = 99
    g.nodes[0].assigned_node_id = "another"
    packs[0]["params"]["count"]["default"] = 100
    assert a.model_dump_json() == frozen
    assert changed_nodes(resolve_recipe(g, packs), a) == {"a"}


def test_display_resolution_reports_legacy_invalid_parameter_without_relaxing_submission():
    """A persisted old value must not take the whole canvas down."""
    g, packs = fixture()
    g.nodes[0].params["count"] = 0
    packs[0]["params"]["count"]["min"] = 1

    with pytest.raises(ValueError, match="must be >= 1"):
        resolve_recipe(g, packs)

    resolved = resolve_recipe(g, packs, tolerate_parameter_errors=True)
    assert resolved.nodes[0].params["count"] == 0
    assert resolved.execution["issues"] == [
        {
            "node_id": "a",
            "kind": "invalid_parameters",
            "message": "参数不合法：parameter 'count': must be >= 1, got 0",  # noqa: RUF001
        }
    ]


def test_view_state_does_not_change_revision():
    g, packs = fixture()
    before = context_revision(g, packs)
    g.nodes[0].position.x = 90
    g.nodes[0].preview_open = "out"
    g.case_preview_nodes = {"input": g.nodes[0].id}
    assert before == context_revision(g, packs)


def test_context_revision_accepts_json_capable_manifest_values():
    """Catalog values may originate from Pydantic manifest fields (e.g. HttpUrl)."""
    g, packs = fixture()
    packs[0]["requires"] = {
        "package_indexes": {"torch": HttpUrl("https://download.pytorch.org/whl/cu128")},
        "package_checks": {"torch": {"module": "torch", "attribute": "version.cuda"}},
    }

    assert context_revision(g, packs) == context_revision(g, deepcopy(packs))


@pytest.mark.parametrize(
    ("field", "before", "after"),
    [
        ("status", "satisfied", "missing"),
        ("issues", [], [{"item": "numpy"}]),
        ("environment_fingerprint", "old", "new"),
        ("packages", {"numpy": "1.26.4"}, {"numpy": "2.3.0"}),
        ("prefix", "/env/old", "/env/new"),
        ("hardware", {"driver_cuda": "13.2"}, {"driver_cuda": "12.8"}),
    ],
)
def test_preparation_revision_tracks_environment_facts(field, before, after):
    graph, catalog = fixture()
    report = {field: before}
    catalog[0]["environment_by_node"] = {"node": report}
    revision = context_revision(graph, catalog)
    report[field] = after
    assert context_revision(graph, catalog) != revision


def test_manifest_requirements_export_url_fields_as_json_primitives():
    requires = Requirements(
        package_indexes={"torch": "https://download.pytorch.org/whl/cu128"},
        package_checks={"torch": PackageCheck(module="torch", attribute="version.cuda")},
    )

    wire = requires.as_dict()
    assert wire["package_indexes"]["torch"] == "https://download.pytorch.org/whl/cu128"
    assert wire["package_checks"]["torch"] == {
        "module": "torch",
        "attribute": "version.cuda",
    }


def test_prepare_paths_before_outputs_exist(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    spec = {"path": ParamSpec(type="path", path_kind="directory")}
    assert resolve_path_params(spec, {"path": "~/future"}, check_exists=False) == {
        "path": str(tmp_path / "future")
    }


def test_comparison_distinguishes_boolean_from_integer():
    g, packs = fixture()
    frozen = resolve_recipe(g, packs)
    frozen.nodes[0].params["flag"] = True
    current = frozen.model_copy(deep=True)
    current.nodes[0].params["flag"] = 1
    assert changed_nodes(current, frozen) == {"a"}


@pytest.mark.parametrize("value", [None, 0, -1, "garbage", "30", True, float("nan"), float("inf")])
def test_numeric_parameter_rejected_during_preparation(value):
    g, packs = fixture()
    packs[0]["params"]["frames_fps"] = {"type": "float", "default": 30, "min": 1e-6}
    g.nodes[0].params["frames_fps"] = value
    with pytest.raises(ValueError, match="frames_fps"):
        resolve_recipe(g, packs)
    shown = resolve_recipe(g, packs, tolerate_parameter_errors=True)
    assert shown.execution["issues"][0]["kind"] == "invalid_parameters"
    assert "frames_fps" in shown.execution["issues"][0]["message"]


def test_numeric_parameter_omission_uses_default():
    g, packs = fixture()
    packs[0]["params"]["frames_fps"] = {"type": "float", "default": 30, "min": 1e-6}
    assert resolve_recipe(g, packs).nodes[0].params["frames_fps"] == 30


def test_preparation_revision_ignores_file_and_api_node_order():
    from hololab.gateway.workflows import GraphEdge

    graph, catalog = fixture()
    graph.nodes.append(graph.nodes[0].model_copy(update={"id": "b"}))
    graph.edges = [
        GraphEdge(id="edge", source="a", sourceHandle="out", target="b", targetHandle="in")
    ]
    before = context_revision(graph, catalog)
    graph.nodes.reverse()
    assert context_revision(graph, catalog) == before
    graph.nodes[0].device = "gpu"
    assert context_revision(graph, catalog) != before
