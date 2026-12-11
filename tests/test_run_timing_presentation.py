import pytest

from hololab.gateway.run_timing import validate


VISUAL = {
    "event": "visual",
    "workflow_id": "114eb8be-83da-41ed-8648-291459e99197",
    "graph_node_id": "target",
    "page_id": "114eb8be-83da-41ed-8648-291459e99198",
    "operation_id": "114eb8be-83da-41ed-8648-291459e99199",
    "request_id": "114eb8be-83da-41ed-8648-291459e99200",
    "job_id": "114eb8be-83da-41ed-8648-291459e99201",
    "snapshot_id": "114eb8be-83da-41ed-8648-291459e99202",
    "visual_source": "react_commit",
    "ws_visibility": "visible",
    "commit_visibility": "hidden",
    "long_task_max_ms": 64.5,
    "ws_running_to_dom_ms": 88.0,
}


@pytest.mark.parametrize("invalid", [
    {"url": "/private/resource"},
    {"snapshot_id": "not-an-id"},
    {"commit_visibility": "unexpected"},
    {"dom_commit_to_frame_ms": True},
    {"long_task_max_ms": float("inf")},
    {"visual_source": "other"},
])
def test_visual_schema_accepts_only_fixed_presentation_fields(invalid):
    assert validate([VISUAL, {**VISUAL, **invalid}]) == ([VISUAL], 1)
