import importlib.util
import json
import struct
from pathlib import Path

import pytest
from colmap4d import colmap_io
from PIL import Image

PACK = Path(__file__).parents[1] / "community_packs/images-add-timestamp@0.2.1"
spec = importlib.util.spec_from_file_location("add_timestamp_positions", PACK / "run.py")
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


@pytest.fixture
def sample(tmp_path):
    inputs = {p: tmp_path / p for p in ("images", "timestamps")}
    for path in inputs.values():
        path.mkdir()
    for i in reversed(range(3)):
        Image.new("RGBA", (4, 3), (i, 64, 128, 32 + i)).save(inputs["images"] / f"p_{i:016d}.png")
    meta = {
        "clock_domain": "capture_epoch",
        "time_unit": "ns",
        "time_convention": "mid_exposure",
        "rig_members": [
            {"position": 2, "image_id": 80},
            {"position": 0, "image_id": 19},
            {"position": 1, "image_id": 3},
        ],
    }
    root = inputs["timestamps"]
    (root / "time_meta.json").write_text(json.dumps(meta))
    (root / "image_names.json").write_text(json.dumps({"80": "c.jpg", "3": "b.jpg", "19": "a.jpg"}))
    (root / "times.bin").write_bytes(
        struct.pack("<Q", 3)
        + b"".join(struct.pack("<Iq", i, t) for i, t in [(80, -14), (19, 100), (3, 7)])
    )
    return {"inputs": inputs, "outputs": {"timed_images": tmp_path / "output"}}, meta


def test_preserves_pixels_alpha_ids_and_sidecars(sample):
    config, _ = sample
    source = config["inputs"]["images"]
    timed = config["inputs"]["timestamps"]
    output = config["outputs"]["timed_images"]
    model = {
        i: colmap_io.Image(i, name, 1, [1, 0, 0, 0], [0, 0, 0])
        for i, name in [(80, "c.jpg"), (3, "b.jpg"), (19, "a.jpg")]
    }
    colmap_io.write_images_bin(timed / "images.bin", model)
    output.mkdir()
    assert worker.run(config) == 3
    mapping = json.loads((output / "image_names.json").read_text())
    assert list(mapping) == ["19", "3", "80"]
    for i, name in enumerate(mapping.values()):
        assert name == f"p_{i:016d}.png"
        assert (output / "images" / name).read_bytes() == (source / name).read_bytes()
        with Image.open(output / "images" / name) as image:
            assert image.getpixel((0, 0)) == (i, 64, 128, 32 + i)
    assert {
        str(i): r.name for i, r in colmap_io.read_images_bin(output / "images.bin").items()
    } == mapping
    for sidecar in ("times.bin", "time_meta.json"):
        assert (timed / sidecar).read_bytes() == (output / sidecar).read_bytes()


@pytest.mark.parametrize(
    "problem, message",
    [
        ("missing_order", "Missing original order"),
        ("repeated_position", "duplicate rig_members position"),
        ("nonconsecutive_position", "unique consecutive position"),
        ("wrong_id", "cover every timestamp IMAGE_ID"),
        ("repeated_id", "cover every timestamp IMAGE_ID"),
        ("wrong_length", "Image array length"),
        ("invalid_clock", "clock_domain"),
        ("bad_pixel", "cannot identify image file"),
        ("duplicate_json_key", "duplicate JSON key"),
    ],
)
def test_rejects_inconsistent_pairs_without_output(sample, problem, message):
    config, meta = sample
    root = config["inputs"]["timestamps"]
    if problem == "missing_order":
        del meta["rig_members"]
    elif problem == "repeated_position":
        meta["rig_members"][0]["position"] = 0
    elif problem == "nonconsecutive_position":
        meta["rig_members"][0]["position"] = 4
    elif problem == "wrong_id":
        meta["rig_members"][0]["image_id"] = 50
    elif problem == "repeated_id":
        meta["rig_members"][0]["image_id"] = 19
    elif problem == "wrong_length":
        (config["inputs"]["images"] / "p_0000000000000002.png").unlink()
    elif problem == "invalid_clock":
        meta["clock_domain"] = " "
    elif problem == "bad_pixel":
        (config["inputs"]["images"] / "p_0000000000000002.png").write_bytes(b"not pixels")
    elif problem == "duplicate_json_key":
        (root / "image_names.json").write_text('{"3":"a.jpg","3":"b.jpg"}')
    (root / "time_meta.json").write_text(json.dumps(meta))
    with pytest.raises((ValueError, OSError), match=message):
        worker.run(config)
    assert not config["outputs"]["timed_images"].exists()


def test_fanout_pairs_outer_positions_and_keeps_the_inner_array(sample, tmp_path):
    import asyncio
    import shutil
    from types import SimpleNamespace

    from hololab.gateway.execution import (
        WorkflowRunError,
        _arrayed_port_depth,
        _discover_arrayed_paths,
        _shard_input_handles,
    )
    from hololab.manifest.schema import load_manifest

    config, _ = sample
    manifest, _ = load_manifest(PACK / "manifest.yaml")
    ports = list(config["inputs"])
    ids = {port: port for port in ports}

    class Handles:
        def __init__(self):
            self.values = {}

        async def get(self, key):
            return self.values.get(key)

        async def register(self, handle):
            self.values[handle.handle_id] = handle

    async def exercise():
        handles = Handles()
        for port in ports:
            outer = tmp_path / f"outer-{port}"
            for i in (1, 0):
                shutil.copytree(config["inputs"][port], outer / f"p_{i:016d}")
            handles.values[port] = SimpleNamespace(
                path=str(outer), tags=["image" if port == "images" else "colmap4d-images"]
            )
        kwargs = dict(
            handles=handles,
            input_handles=ids,
            arrayed_input_ports=ports,
            port_depths={
                p: _arrayed_port_depth(p, manifest.inputs[p].model_dump(), {}) for p in ports
            },
        )
        paths = await _discover_arrayed_paths(**kwargs)
        for i in (1, 0):
            element = f"p_{i:016d}"
            selected = await _shard_input_handles(
                handles=handles,
                input_handles=ids,
                arrayed_input_ports=ports,
                element_id=element,
                producer_node_id="isolated",
                input_paths_by_port=paths,
            )
            inputs = {p: Path((await handles.get(h)).path) for p, h in selected.items()}
            assert all(path.name == element for path in inputs.values())
            output = tmp_path / "aggregate" / element
            assert worker.run({"inputs": inputs, "outputs": {"timed_images": output}}) == 3
        aggregate = tmp_path / "aggregate"
        assert sorted(p.name for p in aggregate.iterdir()) == [f"p_{i:016d}" for i in range(2)]
        shutil.rmtree(Path(paths["timestamps"][1]))
        with pytest.raises(WorkflowRunError, match="disagree on outer length"):
            await _discover_arrayed_paths(**kwargs)

    asyncio.run(exercise())
