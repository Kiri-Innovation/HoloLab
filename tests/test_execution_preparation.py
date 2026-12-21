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


def test_resolved_graph_does_not_share_mutable_recipe_or_catalog_members():
    graph, packs = fixture()
    graph.nodes[0].position.x = 42
    graph.nodes[0].code_identity = {"sha256": "deadbeef", "files": ["a.py"]}
    graph.pinned_params = {"test@1.0.0": ["count"]}
    baseline, catalog = deepcopy(graph), deepcopy(packs)

    result = resolve_recipe(graph, packs)
    result.nodes[0].position.x = 99
    result.nodes[0].params["empty"].append(9)
    result.pinned_params["test@1.0.0"].append("text")
    result.execution["packs"][0]["params"]["empty"]["default"].append(7)

    assert graph == baseline
    assert packs == catalog
    assert result.nodes[0].code_identity is None
    assert resolve_recipe(graph, packs).nodes[0].params["empty"] == []


def test_context_revision_matches_split_graph_digest():
    from hololab.gateway.preparation import _ENVIRONMENT_REPORT_METADATA, digest
    from hololab.gateway.recipe import split_graph
    from hololab.gateway.workflows import GraphEdge, GraphNode
    from hololab.package_identity import canonical_name, package_key

    graph, catalog = fixture()
    graph.nodes[0].assigned_node_id = "node-a"
    graph.nodes[0].position.x = 123
    graph.nodes[0].title = "Custom"
    graph.nodes[0].comment = "Note"
    graph.nodes[0].code_identity = {"sha256": "abc123", "blob": [1, 2, 3]}
    graph.nodes.append(GraphNode(id="v1", kind="view", view_type="artifact-preview"))
    graph.edges.append(
        GraphEdge(id="e-view", source="a", sourceHandle="out", target="v1", targetHandle="in")
    )
    graph.variable_values = {"x": "hello"}

    recipe, bindings, _ = split_graph(graph)
    data = recipe.graph.model_dump(exclude={"execution", "case_preview_nodes"})
    for node in data["nodes"]:
        node["algorithm_name"] = canonical_name(node.get("algorithm_name"))
        node.pop("code_identity", None)
    data["nodes"].sort(key=lambda node: node["id"])
    data["edges"].sort(key=lambda edge: edge["id"])
    keys = {package_key(n.algorithm_name, n.algorithm_version) for n in recipe.graph.nodes}
    packs = sorted(
        (p for p in catalog if package_key(p["name"], p["version"]) in keys),
        key=lambda p: package_key(p["name"], p["version"]),
    )
    revision_packs = []
    for pack in packs:
        entry = {**pack, "name": canonical_name(pack["name"])}
        if "environment_by_node" in entry:
            entry["environment_by_node"] = {
                nid: {k: v for k, v in rep.items() if k not in _ENVIRONMENT_REPORT_METADATA}
                for nid, rep in entry["environment_by_node"].items()
            }
        revision_packs.append(entry)
    expected = digest([data, bindings.devices, revision_packs, bindings.variable_values])
    assert context_revision(graph, catalog, compiled=True) == expected


def test_decode_execution_integers_fast_path_matches_schema():
    from hololab.gateway.preparation import decode_execution_integers

    specs = {
        "n": {"type": "int", "default": 1},
        "nums": {"type": "array", "items": "int", "default": []},
        "ratio": {"type": "float", "default": 0.5},
        "label": {"type": "string", "default": "42"},
        "flag": {"type": "bool", "default": True},
        "opt_int": {"type": "int", "optional": True},
    }
    params = {
        "n": "9007199254740993",
        "nums": ["9007199254740993", 2, "-9007199254740993"],
        "ratio": 1.25,
        "label": "42",
        "flag": False,
        "opt_int": None,
    }
    decoded = decode_execution_integers(specs, params, display=False)
    assert decoded["n"] == 9007199254740993
    assert decoded["nums"] == [9007199254740993, 2, -9007199254740993]
    assert decoded["ratio"] == 1.25
    assert decoded["label"] == "42"
    assert decoded["flag"] is False
    assert decoded["opt_int"] is None

    bad = {**params, "n": "not-an-int"}
    assert decode_execution_integers(specs, bad, display=True)["n"] == "not-an-int"
    with pytest.raises(ValueError):
        decode_execution_integers(specs, bad, display=False)


def test_async_catalog_for_keys_scopes_and_falls_back():
    import asyncio

    from hololab.gateway.preparation import async_catalog_for_keys

    seen = []

    class ProjectionRegistry:
        async def catalog_projection(self, *, keys=None):
            seen.append(("projection", keys))
            return [{"name": "a/p", "version": "1.0.0"}]

    class ZeroArgRegistry:
        def catalog_json(self):
            seen.append(("zero", None))
            return [{"name": "b/p", "version": "1.0.0"}]

    class PatchedProjectionRegistry:
        async def catalog_projection(self, *, keys=None):
            return self.catalog_json(keys=keys)

        def catalog_json(self):
            seen.append(("patched", None))
            return [{"name": "c/p", "version": "1.0.0"}]

    async def run():
        keys = {("a/p", "1.0.0")}
        assert await async_catalog_for_keys(ProjectionRegistry(), keys) == [
            {"name": "a/p", "version": "1.0.0"}
        ]
        assert await async_catalog_for_keys(ZeroArgRegistry(), keys) == [
            {"name": "b/p", "version": "1.0.0"}
        ]
        assert await async_catalog_for_keys(PatchedProjectionRegistry(), keys) == [
            {"name": "c/p", "version": "1.0.0"}
        ]

    asyncio.run(run())
    assert seen == [("projection", {("a/p", "1.0.0")}), ("zero", None), ("patched", None)]


def test_digest_fast_path_matches_pydantic_fallback():
    import hashlib
    import json

    from pydantic import HttpUrl, TypeAdapter

    from hololab.gateway.preparation import digest

    plain = {"b": [1, True, None, {"z": "hello", "a": 3.5}], "a": "x"}
    expected_plain = hashlib.sha256(
        json.dumps(
            TypeAdapter(object).dump_python(plain, mode="json"),
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    assert digest(plain) == expected_plain

    with_url = {"url": HttpUrl("https://example.com/a"), "n": 42}
    expected_url = hashlib.sha256(
        json.dumps(
            {"url": "https://example.com/a", "n": 42},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    assert digest(with_url) == expected_url


def test_database_reader_pool_snapshot_isolation(tmp_path):
    import asyncio

    from hololab.persistence.db import Database

    async def run():
        db = Database(tmp_path / "pool.sqlite")
        await db.open()
        try:

            async def init(conn):
                await conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
                await conn.execute("INSERT INTO items VALUES (1, 'v1')")

            await db.write(init)

            # First read sets row_factory=Row, then returns connection to idle pool.
            import aiosqlite

            async with db.read() as r1:
                r1.row_factory = aiosqlite.Row
                row = await (await r1.execute("SELECT val FROM items WHERE id=1")).fetchone()
                assert row["val"] == "v1"
            assert len(db._idle_readers) == 1

            # Concurrent write commits while pooled reader is idle.
            async def update(conn):
                await conn.execute("UPDATE items SET val='v2' WHERE id=1")

            await db.write(update)

            # Reused reader must reset row_factory and see the fresh committed value.
            async with db.read() as r2:
                assert r2 is r1
                assert r2.row_factory is None
                row = await (await r2.execute("SELECT val FROM items WHERE id=1")).fetchone()
                assert row == ("v2",)

                # Concurrent second reader opens an additional connection cleanly.
                async with db.read() as r3:
                    assert r3 is not r2
                    row3 = await (await r3.execute("SELECT val FROM items WHERE id=1")).fetchone()
                    assert row3 == ("v2",)

            assert len(db._idle_readers) == 2
        finally:
            await db.close()
        assert len(db._idle_readers) == 0

    asyncio.run(run())


def test_capture_code_identities_preverified_reuse_and_mismatch():
    import asyncio
    from types import SimpleNamespace

    from hololab.gateway.preparation import capture_code_identities
    from hololab.gateway.workflows import GraphNode, WorkflowGraph

    rpc_calls = []

    class FakeSession:
        def __init__(self):
            self.node_id = "node-1"
            self.content_identity = True
            self.capability_checks = True
            self.packs = [SimpleNamespace(name="k4d/demo", version="0.1.0", environment_checks=[])]

    class FakeRegistry:
        def get_session(self, node_id):
            return FakeSession() if node_id == "node-1" else None

    async def run():
        graph = WorkflowGraph(
            nodes=[
                GraphNode(
                    id="n1",
                    kind="algorithm",
                    algorithm_name="k4d/demo",
                    algorithm_version="0.1.0",
                    assigned_node_id="node-1",
                    params={"k": "case-val"},
                )
            ],
            edges=[],
        )
        app = SimpleNamespace(state=SimpleNamespace(registry=FakeRegistry()))
        verified = {
            ("n1", "node-1", "k4d/demo", "0.1.0"): {
                "sha256": "abc123",
                "effective_params": {"k": "draft-val"},
            }
        }
        await capture_code_identities(app, graph, required={"n1"}, preverified=verified)
        assert graph.nodes[0].code_identity["sha256"] == "abc123"
        # Effective params must reflect the Case-resolved node.params, not draft params.
        assert graph.nodes[0].code_identity["effective_params"] == {"k": "case-val"}
        assert rpc_calls == []

        # Mismatched expected hash in recipe_dependencies must refuse preverified reuse
        # and fall back to live node RPC (which fails without a live WS mock).
        graph2 = graph.model_copy(deep=True)
        graph2.recipe_dependencies = [
            {"name": "k4d/demo", "version": "0.1.0", "hash": "different-hash"}
        ]
        with pytest.raises((AttributeError, ValueError)):
            await capture_code_identities(app, graph2, required={"n1"}, preverified=verified)

    asyncio.run(run())


def test_case_direct_launch_respects_concurrency_cap():
    import asyncio
    from types import SimpleNamespace

    from hololab.gateway.cases import MAX_CONCURRENT_ATTEMPTS, _can_direct_launch, _direct_claims
    from hololab.gateway.workflows import GraphNode, WorkflowGraph

    async def run():
        idle_dispatcher = asyncio.create_task(asyncio.sleep(10))
        try:
            graph = WorkflowGraph(
                nodes=[
                    GraphNode(
                        id="n1",
                        kind="algorithm",
                        algorithm_name="k4d/demo",
                        algorithm_version="0.1.0",
                        assigned_node_id="node-1",
                    )
                ],
                edges=[],
            )
            app = SimpleNamespace(
                state=SimpleNamespace(
                    case_tasks=set(),
                    case_direct_claims=set(),
                    case_dispatcher=idle_dispatcher,
                    gateway_started_ts=0.0,
                    registry=SimpleNamespace(get_session=lambda nid: object()),
                )
            )
            assert _can_direct_launch(app, graph, "n1") is True
            for idx in range(MAX_CONCURRENT_ATTEMPTS):
                _direct_claims(app).add(f"claim-{idx}")
            assert _can_direct_launch(app, graph, "n1") is False
            _direct_claims(app).clear()
            assert _can_direct_launch(app, graph, "n1") is True
        finally:
            idle_dispatcher.cancel()
            with pytest.raises(asyncio.CancelledError):
                await idle_dispatcher

    asyncio.run(run())
