"""Explicit COLMAP4D 0.2.0 array converters, alpha/time integrity, and cross-node logical locks."""

import importlib.util
import json
import shutil
from pathlib import Path

import colmap4d
import pytest
import yaml
from colmap4d import colmap_io as cio
from PIL import Image

from hololab.gateway.logical_arrays import compile_logical_arrays
from hololab.gateway.workflows import WorkflowGraph
from hololab.manifest.schema import Manifest

ROOT = Path(__file__).resolve().parents[1]
TO_PACK = ROOT / "community_packs/colmap4d-to-array@0.2.0"
FROM_PACK = ROOT / "community_packs/colmap4d-from-array@0.2.0"
PICK_PACK = ROOT / "hololab/builtin_packs/interval-pick@0.1.1"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_model(root: Path) -> None:
    sparse = root / "sparse/0"
    sparse.mkdir(parents=True)
    (root / "images").mkdir()
    cio.write_cameras_bin(
        sparse / "cameras.bin",
        {
            1: cio.Camera(1, "PINHOLE", 4, 4, [4.0, 4.0, 2.0, 2.0]),
            99: cio.Camera(99, "SIMPLE_PINHOLE", 8, 8, [8.0, 4.0, 4.0]),
        },
    )
    imgs, pts, ts, pt = {}, {}, {}, {}
    rows = [
        (1, 1_795_750_274_402_236_317, "RGBA", (12, 34, 56, 78)),
        (2, 1_795_750_274_402_236_317, "RGBA", (90, 12, 34, 200)),
        (3, 1_795_750_274_455_662_688, "RGB", (11, 22, 33)),
    ]
    for iid, t_ns, mode, color in rows:
        imgs[iid] = cio.Image(
            iid, f"{iid}.png", 1, [1, 0, 0, 0], [0, 0, 0], [(1.0, 1.0)], [iid * 10]
        )
        pts[iid * 10] = cio.Point3D(iid * 10, [float(iid), 0.0, 2.0], [255, 0, 0], 0.0, [(iid, 0)])
        ts[iid] = t_ns
        pt[iid * 10] = t_ns
        Image.new(mode, (4, 4), color).save(root / "images" / f"{iid}.png")
    cio.write_images_bin(sparse / "images.bin", imgs)
    cio.write_points3D_bin(sparse / "points3D.bin", pts)
    colmap4d.write_times_bin(sparse / "times.bin", ts)
    colmap4d.write_points_t_bin(sparse / "points_t.bin", pt)
    colmap4d.write_time_meta(
        sparse / "time_meta.json",
        dict(
            colmap4d_spec="1.0",
            time_unit="ns",
            time_convention="mid_exposure",
            points_t_method="track_centroid",
            clock_domain="hololab_test_clock",
        ),
    )


def test_020_manifests_and_code_sync():
    to_m = Manifest.model_validate(yaml.safe_load((TO_PACK / "manifest.yaml").read_text()))
    from_m = Manifest.model_validate(yaml.safe_load((FROM_PACK / "manifest.yaml").read_text()))
    assert to_m.version == "0.2.0" and from_m.version == "0.2.0"
    assert to_m.outputs["frames"].arrayed and to_m.outputs["frames"].dim_labels == ["frame"]
    assert from_m.inputs["frames"].arrayed and from_m.inputs["frames"].dim_labels == ["frame"]
    assert from_m.output_type_packs == {"model": "colmap4d@0.2.0"}
    assert (TO_PACK / "convert.py").read_bytes() == (FROM_PACK / "convert.py").read_bytes()


def test_colmap4d_020_roundtrip_preserves_alpha_timestamps_and_subset(tmp_path):
    conv = _load("colmap4d_array_conv_020", TO_PACK / "convert.py")
    pick = _load("interval_pick_011", PICK_PACK / "interval_pick.py")
    src = tmp_path / "source"
    _make_model(src)

    arr = tmp_path / "arr"
    res = conv.to_array(src, arr)
    assert res["groups"] == 2 and res["points"] == 3
    root_meta = json.loads((arr / conv.SIDECAR).read_text())
    assert root_meta["format"] == conv.ROOT_FORMAT

    restored = tmp_path / "restored"
    conv.from_array(arr, restored)
    for stem in ("cameras", "images", "points3D", "times", "points_t"):
        assert (src / f"sparse/0/{stem}.bin").read_bytes() == (
            restored / f"sparse/0/{stem}.bin"
        ).read_bytes()
    for iid, expected_mode in ((1, "RGBA"), (2, "RGBA"), (3, "RGB")):
        assert (src / f"images/{iid}.png").read_bytes() == (
            restored / f"images/{iid}.png"
        ).read_bytes()
        with Image.open(restored / f"images/{iid}.png") as im:
            assert im.mode == expected_mode

    picked = tmp_path / "picked"
    pick.pick(arr, picked, interval=2, start=0)
    subset = tmp_path / "subset"
    sub_res = conv.from_array(picked, subset)
    assert sub_res["groups"] == 1 and sub_res["images"] == 2 and sub_res["points"] == 2
    assert colmap4d.read_times_bin(subset / "sparse/0/times.bin") == {
        1: 1_795_750_274_402_236_317,
        2: 1_795_750_274_402_236_317,
    }
    shutil.rmtree(src)
    shutil.rmtree(arr)
    shutil.rmtree(picked)
    conv.validate(subset)


def test_colmap4d_020_rejects_missing_or_legacy_provenance(tmp_path):
    conv = _load("colmap4d_array_conv_020_neg", TO_PACK / "convert.py")
    src = tmp_path / "source"
    _make_model(src)
    arr = tmp_path / "arr"
    conv.to_array(src, arr)

    leaf = arr / "p_0000000000000000"
    (leaf / conv.SIDECAR).rename(leaf / ".legacy-provenance.json")
    with pytest.raises(ValueError, match=r"colmap4d-from-array@0\.1\.1"):
        conv.from_array(arr, tmp_path / "out")


def test_from_array_020_cross_node_logical_lock_planning():
    from_m = Manifest.model_validate(yaml.safe_load((FROM_PACK / "manifest.yaml").read_text()))
    lock = {
        "type_ref": "colmap4d@0.2.0",
        "type_identities": {
            "colmap4d@0.2.0": {
                "code_sha256": "b" * 64,
                "manifest_sha256": "a" * 64,
                "codec_sha256": "e" * 64,
            }
        },
        "access": {
            "axis": "frame",
            "element": "colmap4d@0.2.0",
            "element_storage": "dir",
            "sliceable": True,
        },
    }
    producer = from_m.model_dump(mode="json", by_alias=True)
    producer.update(
        manifest_hash="c" * 64,
        node_ids=["node-a", "node-b"],
        array_outputs_by_node={"node-a": {"model": lock}, "node-b": {"model": lock}},
        locations_by_node={
            "node-a": [{"manifest_hash": "c" * 64, "effective": True}],
            "node-b": [{"manifest_hash": "c" * 64, "effective": True}],
        },
    )
    get_index = {
        "name": "builtin/get-index",
        "version": "0.2.0",
        "manifest_hash": "d" * 64,
        "inputs": {"arr": {"tags": ["any"], "arrayed": True, "storage": "any"}},
        "outputs": {"item": {"tags": ["any"], "arrayed": False, "storage": "any"}},
        "array_operation": {"kind": "index", "input": "arr", "output": "item"},
    }
    graph = WorkflowGraph(
        nodes=[
            {
                "id": "restore",
                "algorithm_name": "col4d/colmap4d-from-array",
                "algorithm_version": "0.2.0",
                "assigned_node_id": "node-a",
            },
            {
                "id": "pick_one",
                "algorithm_name": "builtin/get-index",
                "algorithm_version": "0.2.0",
                "assigned_node_id": "node-b",
            },
        ],
        edges=[
            {
                "id": "e1",
                "source": "restore",
                "sourceHandle": "model",
                "target": "pick_one",
                "targetHandle": "arr",
            }
        ],
    )
    compiled = compile_logical_arrays(graph, [producer, get_index])
    assert compiled.nodes[1].logical_array["source_name"] == "col4d/colmap4d-from-array"
    assert compiled.nodes[1].logical_array["source_version"] == "0.2.0"

    # Cross-node mismatch must fail closed when node-b lacks the matching Type Pack lock.
    producer_mismatch = {**producer, "array_outputs_by_node": {"node-a": {"model": lock}}}
    with pytest.raises(ValueError, match="matching source Type Pack installation"):
        compile_logical_arrays(graph, [producer_mismatch, get_index])
