"""Declarative parameter groups: manifest schema, catalog transport, and legacy compatibility."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from hololab.gateway.app import create_app
from hololab.gateway.models import CatalogPackEntry, ParamSpecOut
from hololab.gateway.preparation import effective_parameters
from hololab.gateway.registry import NodeRegistry
from hololab.gateway.workflows import GraphNode, WorkflowGraph, freeze_parameter_pins
from hololab.manifest import ParamGroupSpec, RenderContext, load_manifest, render_manifest
from hololab.manifest.schema import API_VERSION
from hololab.protocol.messages import PackInventoryEntry

BASE_MANIFEST = {
    "apiVersion": API_VERSION,
    "kind": "Algorithm",
    "name": "community/grouped-demo",
    "version": "0.1.0",
    "description": "Demo pack with parameter groups.",
    "inputs": {"scene": {"tags": ["colmap4d"]}},
    "outputs": {"result": {"tags": ["colmap4d"]}},
    "runtime": {"env": "kiri"},
    "exec": {
        "shell": "python run.py --max-size {{ params.max_size }} --iters {{ params.iters }} --mode {{ params.mode }}"
    },
}


def _write_manifest(tmp_path: Path, data: dict, subdir: str = "pack") -> Path:
    path = tmp_path / subdir / "manifest.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    return path


def test_legacy_manifest_without_param_groups_stays_flat(tmp_path: Path) -> None:
    data = {
        **BASE_MANIFEST,
        "params": {
            "max_size": {"type": "int", "default": 512, "min": 16},
            "iters": {"type": "int", "default": 60, "min": 1},
            "mode": {"type": "enum", "values": ["fast", "full"], "default": "fast"},
        },
    }
    manifest, _ = load_manifest(_write_manifest(tmp_path, data))
    assert manifest.param_groups == []
    assert list(manifest.params.keys()) == ["max_size", "iters", "mode"]
    assert all(spec.group is None for spec in manifest.params.values())


def test_param_groups_parse_order_defaults_and_flat_execution(tmp_path: Path) -> None:
    data = {
        **BASE_MANIFEST,
        "param_groups": [
            {
                "id": "core",
                "title": "核心设置",
                "description": "常用分辨率与模式",
                "collapsed": False,
            },
            {
                "id": "solver",
                "title": "求解器高级项",
                "collapsed": True,
            },
        ],
        "params": {
            "max_size": {"type": "int", "default": 512, "min": 16, "group": "core", "pinned": True},
            "iters": {"type": "int", "default": 60, "min": 1, "group": "solver"},
            "mode": {"type": "enum", "values": ["fast", "full"], "default": "fast"},
        },
    }
    manifest, _ = load_manifest(_write_manifest(tmp_path, data))
    assert [g.id for g in manifest.param_groups] == ["core", "solver"]
    assert manifest.param_groups[0] == ParamGroupSpec(
        id="core", title="核心设置", description="常用分辨率与模式", collapsed=False
    )
    assert manifest.param_groups[1].collapsed is True
    assert manifest.params["max_size"].group == "core"
    assert manifest.params["iters"].group == "solver"
    assert manifest.params["mode"].group is None

    # Execution templates and runtime params stay flat and unaffected by grouping.
    rendered = render_manifest(
        manifest,
        RenderContext(
            inputs={"scene": "/in/scene"},
            outputs={"result": "/out/result"},
            params={"max_size": 768, "iters": 80, "mode": "full"},
        ),
    )
    assert "--max-size 768 --iters 80 --mode full" in rendered.shell


def test_param_groups_validation_errors(tmp_path: Path) -> None:
    # 1. Unknown group reference when param_groups declared
    bad_ref = {
        **BASE_MANIFEST,
        "param_groups": [{"id": "core", "title": "Core"}],
        "params": {
            "max_size": {"type": "int", "default": 512, "group": "typo_group"},
            "iters": {"type": "int", "default": 60},
            "mode": {"type": "string", "default": "fast"},
        },
    }
    with pytest.raises(ValueError, match="unknown param group 'typo_group'"):
        load_manifest(_write_manifest(tmp_path, bad_ref, "bad_ref"))

    # 2. Group reference when no top-level param_groups declared
    undeclared = {
        **BASE_MANIFEST,
        "params": {
            "max_size": {"type": "int", "default": 512, "group": "core"},
            "iters": {"type": "int", "default": 60},
            "mode": {"type": "string", "default": "fast"},
        },
    }
    with pytest.raises(ValueError, match="unknown param group 'core'"):
        load_manifest(_write_manifest(tmp_path, undeclared, "undeclared"))

    # 3. Duplicate group IDs
    dup = {
        **BASE_MANIFEST,
        "param_groups": [
            {"id": "core", "title": "Core"},
            {"id": "core", "title": "Core 2"},
        ],
        "params": {"max_size": {"type": "int", "default": 512, "group": "core"}},
    }
    with pytest.raises(ValueError, match="duplicate param_groups id 'core'"):
        load_manifest(_write_manifest(tmp_path, dup, "dup"))

    # 4. Strict boolean collapsed
    for bad_collapsed in ("true", 1, None):
        bad_bool = {
            **BASE_MANIFEST,
            "param_groups": [{"id": "core", "title": "Core", "collapsed": bad_collapsed}],
            "params": {"max_size": {"type": "int", "default": 512, "group": "core"}},
        }
        with pytest.raises(ValueError):
            load_manifest(_write_manifest(tmp_path, bad_bool, f"bad_bool_{bad_collapsed}"))

    # 5. Alias typos rejected explicitly
    for alias in ("section", "param_group", "group_id"):
        bad_alias = {
            **BASE_MANIFEST,
            "param_groups": [{"id": "core", "title": "Core"}],
            "params": {"max_size": {"type": "int", "default": 512, alias: "core"}},
        }
        with pytest.raises(ValueError, match="Unknown group field"):
            load_manifest(_write_manifest(tmp_path, bad_alias, f"alias_{alias}"))

    for group_alias in ("label", "name", "open", "expanded", "default_collapsed"):
        bad_group_alias = {
            **BASE_MANIFEST,
            "param_groups": [{"id": "core", "title": "Core", group_alias: True}],
            "params": {"max_size": {"type": "int", "default": 512, "group": "core"}},
        }
        with pytest.raises(ValueError, match="Unknown param_groups field"):
            load_manifest(_write_manifest(tmp_path, bad_group_alias, f"galias_{group_alias}"))


def test_unknown_nested_param_and_group_keys_warn_without_crashing(tmp_path: Path, caplog) -> None:
    """Forward-compatible extra='ignore' still warns instead of silently dropping."""
    data = {
        **BASE_MANIFEST,
        "param_groups": [
            {"id": "core", "title": "Core", "future_badge": "beta"},
        ],
        "params": {
            "max_size": {"type": "int", "default": 512, "group": "core", "future_hint": "px"},
        },
    }
    with caplog.at_level(logging.WARNING, logger="hololab.manifest"):
        manifest, _ = load_manifest(_write_manifest(tmp_path, data))
    assert manifest.params["max_size"].group == "core"
    messages = [r.getMessage() for r in caplog.records if r.name == "hololab.manifest"]
    assert any("future_badge" in m for m in messages)
    assert any("future_hint" in m for m in messages)


def test_catalog_api_roundtrip_grouped_and_legacy_packs(tmp_path: Path) -> None:
    grouped_path = _write_manifest(
        tmp_path,
        {
            **BASE_MANIFEST,
            "name": "community/grouped-pack",
            "param_groups": [
                {"id": "basic", "title": "基础参数", "description": "常用项", "collapsed": False},
                {"id": "advanced", "title": "细节调节", "collapsed": True},
            ],
            "params": {
                "max_size": {
                    "type": "int",
                    "default": 512,
                    "min": 16,
                    "group": "basic",
                    "pinned": True,
                },
                "iters": {"type": "int", "default": 60, "min": 1, "group": "advanced"},
                "mode": {"type": "string", "default": "fast"},
            },
        },
        "grouped",
    )
    legacy_path = _write_manifest(
        tmp_path,
        {
            **BASE_MANIFEST,
            "name": "community/legacy-pack",
            "params": {
                "max_size": {"type": "int", "default": 512},
            },
        },
        "legacy",
    )

    with TestClient(create_app(db_path=tmp_path / "catalog.sqlite")) as client:
        client.app.state.registry._sessions["node-1"] = SimpleNamespace(
            node_id="node-1",
            pack_dirs=[],
            envs={},
            packs=[
                PackInventoryEntry(
                    name="community/grouped-pack",
                    version="0.1.0",
                    manifest_hash="h1",
                    manifest_path=str(grouped_path),
                    source_dir=str(grouped_path.parent),
                ),
                PackInventoryEntry(
                    name="community/legacy-pack",
                    version="0.1.0",
                    manifest_hash="h2",
                    manifest_path=str(legacy_path),
                    source_dir=str(legacy_path.parent),
                ),
            ],
        )

        resp = client.get("/api/pack-catalog")
        assert resp.status_code == 200
        by_name = {entry["name"]: entry for entry in resp.json()}

        grouped = by_name["community/grouped-pack"]
        assert grouped["param_groups"] == [
            {"id": "basic", "title": "基础参数", "description": "常用项", "collapsed": False},
            {"id": "advanced", "title": "细节调节", "description": None, "collapsed": True},
        ]
        assert grouped["params"]["max_size"]["group"] == "basic"
        assert grouped["params"]["max_size"]["pinned"] is True
        assert grouped["params"]["iters"]["group"] == "advanced"
        assert grouped["params"]["mode"]["group"] is None
        validated = CatalogPackEntry.model_validate(grouped)
        assert [g.id for g in validated.param_groups] == ["basic", "advanced"]
        assert ParamSpecOut.model_validate(grouped["params"]["max_size"]).group == "basic"

        legacy = by_name["community/legacy-pack"]
        assert legacy["param_groups"] == []
        assert legacy["params"]["max_size"]["group"] is None

        # Runtime defaults and pin freezing remain flat and unchanged.
        assert effective_parameters({}, grouped) == {"max_size": 512, "iters": 60, "mode": "fast"}
        graph = WorkflowGraph(
            nodes=[
                GraphNode(
                    id="n1",
                    algorithm_name="community/grouped-pack",
                    algorithm_version="0.1.0",
                )
            ]
        )
        frozen = freeze_parameter_pins(graph, [grouped])
        assert frozen.pinned_params == {"community/grouped-pack@0.1.0": ["max_size"]}


def test_real_pi4_segment_track_manifest_and_catalog(caplog) -> None:
    manifest_path = Path(
        "/cloud/cloud-ssd1/Kiri4DGS/packages/Pi4/packs/pi4-segment-track/manifest.yaml"
    )
    if not manifest_path.is_file():
        pytest.skip("local Pi4 repository not present")

    with caplog.at_level(logging.WARNING, logger="hololab.manifest"):
        manifest, manifest_hash = load_manifest(manifest_path)

    warnings = [r.getMessage() for r in caplog.records if r.name == "hololab.manifest"]
    assert warnings == [], f"unexpected manifest warnings: {warnings}"
    assert manifest.name == "k4d/pi4-segment-track"
    assert len(manifest.param_groups) == 7
    assert len(manifest.params) == 50

    declared_ids = {g.id for g in manifest.param_groups}
    counts = {g.id: 0 for g in manifest.param_groups}
    for param_name, spec in manifest.params.items():
        assert spec.group in declared_ids, f"{param_name} missing valid group"
        counts[spec.group] += 1
        assert f"{{{{ params.{param_name} }}}}" in manifest.exec.shell
    assert all(count > 0 for count in counts.values()), counts
    assert sum(counts.values()) == len(manifest.params)

    registry = NodeRegistry(None)
    registry._sessions["kiri4090"] = SimpleNamespace(
        node_id="kiri4090",
        pack_dirs=[str(manifest_path.parents[1])],
        envs={},
        packs=[
            PackInventoryEntry(
                name=manifest.name,
                version=manifest.version,
                manifest_hash=manifest_hash,
                manifest_path=str(manifest_path),
                source_dir=str(manifest_path.parents[1]),
            )
        ],
    )
    catalog = registry.catalog_json()
    assert len(catalog) == 1
    entry = catalog[0]
    assert [g["id"] for g in entry["param_groups"]] == [g.id for g in manifest.param_groups]
    assert len(entry["params"]) == 50
    assert all(p["group"] in declared_ids for p in entry["params"].values())
