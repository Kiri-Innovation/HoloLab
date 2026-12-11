import pytest

from hololab.gateway.preparation import configuration_diff, resolve_recipe
from hololab.gateway.workflows import GraphNode, WorkflowGraph
from hololab.manifest.int64 import parse_int64
from hololab.manifest.schema import ParamSpec
from hololab.typed_worker import effective_params

START = 1795750274402236160
END = 1795750276233690624
PACK = {
    "name": "col4d/colmap4d-trim",
    "version": "0.2.1",
    "params": {
        "start_time_ns": {"type": "int"},
        "end_time_ns": {"type": "int"},
        "counts": {"type": "array", "items": "int", "default": [10]},
    },
    "inputs": {},
    "outputs": {},
}


def make_graph(start, end):
    return WorkflowGraph(
        nodes=[
            GraphNode(
                id="trim",
                algorithm_name=PACK["name"],
                algorithm_version=PACK["version"],
                params={"start_time_ns": start, "end_time_ns": end},
            )
        ]
    )


def test_legacy_snapshot_and_untouched_browser_graph_are_equal():
    legacy = resolve_recipe(make_graph(START, END), [PACK], parameter_mode="run")
    draft = make_graph(str(START), str(END))
    shown = resolve_recipe(draft, [PACK], parameter_mode="display")
    assert configuration_diff(shown, legacy) == []
    assert draft.nodes[0].params == {"start_time_ns": str(START), "end_time_ns": str(END)}

    draft.nodes[0].params["end_time_ns"] = str(END - 1)
    prepared = resolve_recipe(draft, [PACK], parameter_mode="run")
    assert prepared.nodes[0].params == {
        "start_time_ns": START,
        "end_time_ns": END - 1,
        "counts": [10],
    }
    assert len(configuration_diff(prepared, legacy)) == 1


def test_bound_variable_and_integer_arrays_decode_to_native_worker_values():
    draft = make_graph(str(START), END)
    draft.nodes[0].params["counts"] = [10, str(-(2**63)), str(2**63 - 1)]
    draft.variables = WorkflowGraph.model_validate(
        {"variables": {"upper": {"type": "int", "default": str(END)}}}
    ).variables
    draft.nodes[0].param_bindings["end_time_ns"] = "upper"
    prepared = resolve_recipe(draft, [PACK], parameter_mode="run")
    specs = {name: ParamSpec.model_validate(spec) for name, spec in PACK["params"].items()}
    assert effective_params(specs, prepared.nodes[0].params) == {
        "start_time_ns": START,
        "end_time_ns": END,
        "counts": [10, -(2**63), 2**63 - 1],
    }


@pytest.mark.parametrize("value", [0, -1, 2**53 - 1, 2**53, 2**53 + 1, -(2**63), 2**63 - 1])
def test_valid_int64_values(value):
    assert parse_int64("time", value) == value
    if abs(value) >= 2**53:
        assert parse_int64("time", str(value)) == value


@pytest.mark.parametrize(
    "value",
    [
        True,
        1.0,
        "1",
        "1.0",
        "9e18",
        " 9007199254740993",
        "9007199254740993\n",
        "09007199254740993",
        "+9007199254740993",
        2**63,
        -(2**63) - 1,
        str(2**63),
        str(-(2**63) - 1),
    ],
)
def test_invalid_int64s_are_rejected_before_dispatch(value):
    with pytest.raises(ValueError, match="signed int64"):
        resolve_recipe(make_graph(value, END), [PACK], parameter_mode="run")
