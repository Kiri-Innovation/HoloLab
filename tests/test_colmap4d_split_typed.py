"""Split release contract, exercised through the rendered worker and as values."""

import importlib.util
import os
import struct
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
import yaml
from colmap4d import colmap_io as cio
from colmap4d import sidecar
from PIL import Image as PILImage
from PIL import PngImagePlugin

from hololab.locked_codecs import locked_codecs
from hololab.manifest.render import RenderContext, render_manifest
from hololab.pack_install import install
from hololab.pack_publish import publish
from hololab.type_pack import TypeManifest
from hololab.typed_values import Colmap4D, Image, RunContext, codec
from hololab.typed_worker import Invocation

ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = Path(
    os.environ.get(
        "HOLOLAB_COLMAP4D_INTEGRATION", ROOT.parent / "packages/colmap4d/integrations/hololab"
    )
)
PACK = INTEGRATION / "algorithms/colmap4d-split"
MANIFEST = PACK / "manifest.yaml"
if not MANIFEST.is_file():
    pytest.skip("requires the sibling Colmap4D integration checkout", allow_module_level=True)
NS = (4, -(2**63), -(2**63))


def type_manifests():
    return {
        p.parent.name: TypeManifest.model_validate(yaml.safe_load(p.read_bytes()))
        for p in (INTEGRATION / "types").glob("*/manifest.yaml")
    }


@pytest.fixture(scope="module")
def installed_split(tmp_path_factory):
    root = tmp_path_factory.mktemp("typed-split")
    registry = (root / "registry").as_uri()
    for pack in sorted((PACK.parent.parent / "types").iterdir()):
        publish(pack, registry, "test", publisher_scope="col4d")
    release = publish(PACK, registry, "test")
    result = install(f"{release.name}@{release.version}", [registry], root / "installed", [])
    return Path(result["manifest"])


def rows(path, writer, records):
    # Reference writers sort keys. Combine independently encoded records to
    # exercise physical rows whose IDs are deliberately out of order.
    payload = bytearray(struct.pack("<Q", len(records)))
    for item in records:
        writer(path, {item.id: item})
        payload.extend(path.read_bytes()[8:])
    path.write_bytes(payload)


def source(root, ids=(91, 7, 18), *, variant=False, layout="sparse/0", binary=True):
    sparse = root / layout
    pixels = root / "images"
    sparse.mkdir(parents=True)
    pixels.mkdir()
    camera = 0 if variant else 29
    point_ids = [390, 19, 0] if variant else [800, 3, 17]
    names = ["u.png", "b.png", "s.png"] if variant else ["z.png", "w.png", "a.png"]
    meta = dict(
        colmap4d_spec="1.0",
        time_unit="ns",
        time_convention="mid_exposure",
        clock_domain="test.clock",
        points_t_method="track_centroid",
        devices={"private-name": {"camera_id": camera}},
        private=names,
    )
    sidecar.write_time_meta(sparse / "time_meta.json", meta)
    images, points = [], []
    for slot, (iid, pid, name) in enumerate(zip(ids, point_ids, names, strict=True)):
        obs = [(0.25, 0.75)] * (slot if variant else 1)
        images.append(
            cio.Image(
                iid,
                name,
                camera,
                [1.0, 0.0, 0.0, 0.0],
                [float(slot), 0.0, 0.0],
                obs,
                [pid] * len(obs),
            )
        )
        points.append(
            cio.Point3D(
                pid,
                [float(slot), 0.0, 2.0],
                [slot, 5, 7],
                float(slot + variant),
                [(iid, j) for j in range(len(obs))],
            )
        )
        info = PngImagePlugin.PngInfo()
        info.add_text("Name", name)
        info.add_text("Timestamp", str(iid))
        PILImage.new("RGBA", (8, 8), (slot, 16, 64, 120)).save(pixels / name, pnginfo=info)
    if binary:
        cio.write_cameras_bin(
            sparse / "cameras.bin",
            {
                camera: cio.Camera(camera, "PINHOLE", 8, 8, [4.0, 4.0, 4.0, 4.0]),
            },
        )
        rows(sparse / "images.bin", cio.write_images_bin, images)
        rows(sparse / "points3D.bin", cio.write_points3D_bin, points)
    else:
        (sparse / "cameras.txt").write_text(f"{camera} PINHOLE 8 8 4 4 4 4\n")
        (sparse / "images.txt").write_text(
            "".join(
                f"{im.id} 1 0 0 0 {im.tvec[0]} 0 0 {camera} {im.name}\n"
                + " ".join(
                    f"{x} {y} {pid}" for (x, y), pid in zip(im.xys, im.point3D_ids, strict=True)
                )
                + "\n"
                for im in images
            )
        )
        (sparse / "points3D.txt").write_text(
            "".join(
                " ".join(
                    map(
                        str, [p.id, *p.xyz, *p.rgb, p.error, *(i for pair in p.track for i in pair)]
                    )
                )
                + "\n"
                for p in points
            )
        )
    for stem, ids_ in (("times", ids), ("points_t", point_ids)):
        writer = getattr(sidecar, f"write_{stem}_{'bin' if binary else 'txt'}")
        writer(sparse / f"{stem}.{'bin' if binary else 'txt'}", dict(zip(ids_, NS, strict=True)))
    return sparse


def run_worker(model, root, manifest):
    root.mkdir()
    call = Invocation(manifest)
    out = {port: root / port for port in call.manifest.outputs}
    for path in out.values():
        path.mkdir()
    ctx = RenderContext(
        inputs={"colmap4d": str(model)},
        outputs={k: str(p) for k, p in out.items()},
        pack_dir=str(manifest.parent),
        scratch_dir=str(root / "scratch"),
    )
    rendered = render_manifest(call.manifest, ctx)
    subprocess.run(
        ["bash", "-c", rendered.shell],
        check=True,
        env={**os.environ, "PATH": str(Path(sys.executable).parent) + ":" + os.environ["PATH"]},
    )
    assert all((path / ".hololab-done").is_file() for path in out.values())
    return out


def payloads(root):
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def assert_outputs(out):
    cams, points, pixels = (out[name] for name in ("4d_cams", "4d_points", "4d_images"))
    cameras = cio.read_cameras_bin(cams / "cameras.bin")
    poses = cio.read_images_bin(cams / "images.bin")
    cloud = cio.read_points3D_bin(points / "points3D.bin")
    assert list(cameras) == list(poses) == list(cloud) == [1, 2, 3]
    expected_times = {1: NS[1], 2: NS[2], 3: NS[0]}
    assert (
        sidecar.read_times_bin(cams / "times.bin")
        == sidecar.read_points_t_bin(points / "points_t.bin")
        == expected_times
    )
    for local, slot in enumerate([1, 2, 0], 1):
        pose, point = poses[local], cloud[local]
        assert pose.camera_id == local and cameras[local].params == [4.0, 4.0, 4.0, 4.0]
        assert pose.qvec == [1.0, 0.0, 0.0, 0.0] and pose.tvec == [slot, 0.0, 0.0]
        assert pose.xys == pose.point3D_ids == point.track == []
        assert point.error == 0 and point.xyz == [slot, 0.0, 2.0] and point.rgb == [slot, 5, 7]
        assert not (pixels / "images" / pose.name).exists()
        with PILImage.open(sorted((pixels / "images").iterdir())[local - 1]) as raster:
            assert raster.mode == "RGBA" and not raster.info
            assert raster.tobytes() == bytes((slot, 16, 64, 120)) * 64
    meta = dict(
        colmap4d_spec="1.0",
        time_unit="ns",
        time_convention="mid_exposure",
        clock_domain="test.clock",
    )
    assert (
        sidecar.read_time_meta(cams / "time_meta.json")
        == sidecar.read_time_meta(points / "time_meta.json")
        == meta
    )
    assert {p.name for p in pixels.iterdir()} == {"images", ".hololab-done"}


@pytest.mark.parametrize("binary, layout", [(True, "sparse"), (False, ".")])
def test_worker_identity_and_pixels(tmp_path, binary, layout, installed_split):
    a, b = tmp_path / "a", tmp_path / "b"
    source(a)
    source(b, (16, 42, 0), variant=True, layout=layout, binary=binary)
    output = run_worker(a, tmp_path / "out-a", installed_split)
    assert_outputs(output)
    run_worker(b, tmp_path / "out-b", installed_split)
    assert payloads(tmp_path / "out-a") == payloads(tmp_path / "out-b")


def import_file(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_direct_values_and_default_codec(tmp_path, monkeypatch, installed_split):
    model = tmp_path / "source"
    sparse = source(model)
    call = Invocation(installed_split)
    spec = call.manifest.inputs["colmap4d"]
    ctx = RunContext(tmp_path / "scratch")
    default = codec(spec)
    assert default is Colmap4D
    original = default.read(model, spec=spec, io=ctx)
    original.write(tmp_path / "full-copy", spec=spec, io=ctx)
    assert payloads(model) == payloads(tmp_path / "full-copy")
    assert cio.read_points3D_bin(sparse / "points3D.bin")[800].track
    with locked_codecs(installed_split, call.type_packs) as codecs:
        adapter = import_file(installed_split.parent / "split_colmap4d.py", "split_adapter")
        assert adapter.TimedScene is codecs["colmap4d"]
        projected = adapter.TimedScene.read(model, spec=spec, io=ctx)
        projected.write(tmp_path / "locked-full-copy", spec=spec, io=ctx)
        assert payloads(model) == payloads(tmp_path / "locked-full-copy")
        by_path = call._invoke({"colmap4d": model}, {}, ctx, codecs)
        with_bytes = replace(
            projected,
            frames=tuple(
                replace(frame, pixels=Image(frame.pixels.encoded.read_bytes()))
                for frame in projected.frames
            ),
            samples=replace(
                projected.samples,
                xyz=projected.samples.xyz.copy(),
                rgb=projected.samples.rgb.copy(),
                times=projected.samples.times.copy(),
            ),
        )
        by_value = call._invoke({"colmap4d": with_bytes}, {}, ctx, codecs)

        def fail(*args, **kwargs):
            pytest.fail("algorithm attempted I/O")

        with monkeypatch.context() as m:
            m.setattr(Path, "open", fail)
            m.setattr("builtins.open", fail)
            m.setattr("io.open", fail)
            m.setattr("os.open", fail)
            pure = adapter.split(colmap4d=with_bytes, params={}, ctx=ctx)

    for key in pure:
        folders = [tmp_path / f"{key}-{i}" for i in range(3)]
        for result, folder in zip((by_path, by_value, pure), folders, strict=True):
            result[key].write(folder, spec=call.manifest.outputs[key], io=ctx)
        assert payloads(folders[0]) == payloads(folders[1]) == payloads(folders[2])
    assert not ctx.scratch.exists()


@pytest.mark.parametrize(
    "defect",
    [
        "no-time",
        "partial-times",
        "duplicate-points",
        "missing-pixels",
        "pixel-size",
        "invalid-clock",
    ],
)
def test_reject_incomplete_input(tmp_path, defect, installed_split):
    model = tmp_path / "source"
    sparse = source(model)
    if defect == "no-time":
        (sparse / "times.bin").unlink()
    elif defect == "partial-times":
        sidecar.write_times_bin(sparse / "times.bin", {91: 5})
    elif defect == "duplicate-points":
        (sparse / "points_t.bin").write_bytes(struct.pack("<QQqQqQq", 3, 3, 0, 3, 0, 800, 4))
    elif defect == "missing-pixels":
        (model / "images/z.png").unlink()
    elif defect == "pixel-size":
        PILImage.new("RGB", (2, 2)).save(model / "images/z.png")
    else:
        sidecar.write_time_meta(sparse / "time_meta.json", {})
    with pytest.raises(ValueError, match="expected one matching type"):
        Invocation(installed_split).invoke(
            {"colmap4d": model}, {}, RunContext(tmp_path / "scratch")
        )


def test_cams_points_only_reader(tmp_path, installed_split):
    model = tmp_path / "source"
    source(model)
    out = run_worker(model, tmp_path / "result", installed_split)
    # The Vista4D render entry receives only cameras and points and uses the
    # camera records' NAME solely as a local label when it produces new pixels.
    vista = ROOT.parent / "packages/Vista4D/packs/colmap4d-render-video@0.3.0/run.py"
    if not vista.is_file():
        pytest.skip("Vista4D checkout unavailable")
    reader = import_file(vista, "vista_reader")
    frames = reader.cameras(out["4d_cams"])
    records, times = reader.load_points(out["4d_points"])
    assert [frame[2] for frame in frames] == list(times) == [NS[1], NS[2], NS[0]]
    assert [frame[0].camera_id for frame in frames] == [1, 2, 3]
    assert np.array_equal(records["xyz"][:, 0], [1, 2, 0])
    assert reader.camera_matrices(*frames[0][:2])[2:] == (8, 8)
    pytest.importorskip("torch")
    render_output = tmp_path / "rendered"
    result = reader.run(
        {
            "inputs": {k: str(out[k]) for k in ("4d_cams", "4d_points")},
            "outputs": {"4d_images": str(render_output)},
            "params": {"device": "cpu", "max_frames": 2},
        }
    )
    assert [row["t_ns"] for row in result["frames"]] == [NS[1], NS[2]]
    assert len(list((render_output / "images").rglob("*.png"))) == 2


def test_legacy_merge_and_timed_pixel_consumers_reject_independent_components(
    tmp_path, installed_split
):
    model = tmp_path / "source"
    source(model)
    out = run_worker(model, tmp_path / "result", installed_split)
    packs = ROOT / "community_packs"
    merge = subprocess.run(
        [
            sys.executable,
            str(packs / "merge-colmap4d@0.5.0/merge_colmap4d.py"),
            "--cams",
            str(out["4d_cams"]),
            "--points",
            str(out["4d_points"]),
            "--images",
            str(out["4d_images"]),
            "--output",
            str(tmp_path / "merged"),
        ],
        text=True,
        capture_output=True,
    )
    assert merge.returncode != 0 and "Missing or external/symlink pixel file" in merge.stderr
    add_time = import_file(packs / "images-add-timestamp@0.2.0/run.py", "add_time")
    with pytest.raises(FileNotFoundError, match=r"times\.bin"):
        add_time.run(
            {
                "inputs": {"timestamps": out["4d_images"], "images": model / "images"},
                "outputs": {"timed_images": tmp_path / "timed"},
            }
        )


def test_integration_root_discovers_split_and_all_colmap4d_types():
    from hololab.manifest.schema import load_manifest
    from hololab.node.packs import scan_multi_packs
    from hololab.type_registry import TypeRegistry

    integration = PACK.parent.parent
    packs = scan_multi_packs([integration])
    manifest, _ = load_manifest(MANIFEST)
    assert (manifest.name, manifest.version) in {
        (p.manifest.name, p.manifest.version) for p in packs
    }
    registry = TypeRegistry([integration], bundled=False)
    bundled = TypeRegistry()
    types = type_manifests()
    assert set(registry.definitions) == set(types)
    for name, definition in registry.definitions.items():
        fallback = bundled.get(name)
        assert definition.declaration["version"] == types[name].version
        assert definition.declaration["codec"] == types[name].codec
        if fallback is None:
            continue
        assert {
            key: definition.declaration[key] for key in fallback.declaration
        } == fallback.declaration
        for path in fallback.directory.iterdir():
            if path.is_file() and path.name != "manifest.yaml":
                assert (definition.directory / path.name).read_bytes() == path.read_bytes()


def test_gateway_serves_colmap4d_types_from_the_local_integration(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import hololab.type_registry as types
    from hololab.gateway.app import create_app
    from hololab.node.config import NodeConfig, write_node_config

    integration = PACK.parent.parent
    monkeypatch.setenv("HOLOLAB_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(types, "registry", types.TypeRegistry())
    write_node_config(NodeConfig(pack_dirs=[integration]))
    with TestClient(create_app(db_path=tmp_path / "gateway.sqlite")) as client:
        definitions = client.get("/api/types").json()["types"]
        assert set(type_manifests()) <= {definition["name"] for definition in definitions}
        assert (
            types.registry.get("colmap4d-images").directory == integration / "types/colmap4d-images"
        )
        for asset in ("viewer.html", "sequence.js", "preview-video.js", "preview-cache.js"):
            response = client.get(f"/api/types/colmap4d-images/assets/{asset}")
            assert response.status_code == 200
            assert response.content == (integration / "types/colmap4d-images" / asset).read_bytes()


def test_type_lock_ignores_new_release_and_detects_installed_tampering(tmp_path):
    import json
    import shutil

    root = PACK.parent.parent
    registry = (tmp_path / "registry").as_uri()
    for pack in (root / "types").iterdir():
        publish(pack, registry, "test", publisher_scope="col4d")
    release = publish(PACK, registry, "test")
    ref = f"{release.name}@{release.version}"
    installed = tmp_path / "installed"
    manifest = Path(install(ref, [registry], installed, [])["manifest"])
    lock = manifest.parent.parent / ".hololab-types.json"
    before = lock.read_bytes()
    changed = shutil.copytree(root / "types/colmap4d-images", tmp_path / "new-image-type")
    declaration = changed / "manifest.yaml"
    declaration.write_text(declaration.read_text().replace("version: 0.1.0", "version: 0.2.0"))
    publish(changed, registry, "test", publisher_scope="col4d")
    assert install(ref, [], installed, [])["manifest"] == str(manifest)
    assert lock.read_bytes() == before
    types = type_manifests()
    refs = set(yaml.safe_load(MANIFEST.read_bytes())["exec"]["typed"]["type_packs"].values())
    pending = list(refs)
    while pending:
        dependencies = set(types[pending.pop().split("@")[0]].dependencies) - refs
        pending.extend(dependencies)
        refs.update(dependencies)
    assert set(json.loads(before)["releases"]) == refs
    codec_path = next(manifest.parent.parent.glob(".types/*/content/colmap4d_images_codec.py"))
    codec_path.write_text("raise RuntimeError('must never execute')")
    with pytest.raises(ValueError, match="locked Type codec SHA-256 mismatch"):
        Invocation(manifest).invoke({}, {}, RunContext(tmp_path / "scratch"))


@pytest.mark.parametrize("defect", ["missing", "hash", "conflict"])
def test_failed_type_install_is_not_discoverable(tmp_path, defect):
    import shutil

    from hololab.node.packs import scan_packs

    root = PACK.parent.parent
    registry_dir = tmp_path / "registry"
    registry = registry_dir.as_uri()
    for pack in (root / "types").iterdir():
        if pack.name == "colmap4d-images" and defect == "missing":
            continue
        if pack.name == "colmap4d-point-cloud" and defect == "conflict":
            pack = shutil.copytree(pack, tmp_path / pack.name)
            declaration = pack / "manifest.yaml"
            declaration.write_text(
                declaration.read_text().replace(
                    f"colmap4d-cams@{type_manifests()['colmap4d-cams'].version}",
                    "colmap4d-cams@999.0.0",
                )
            )
        release = publish(pack, registry, "test", publisher_scope="col4d")
        if pack.name == "colmap4d-images" and defect == "hash":
            archive = registry_dir / release.archive
            payload = archive.read_bytes()
            archive.write_bytes(bytes([payload[0] ^ 1]) + payload[1:])
    # Supply both versions so this exercises version conflict, even if the
    # dependency walk sees the transitive version before the directly pinned one.
    if defect == "conflict":
        cams = shutil.copytree(root / "types/colmap4d-cams", tmp_path / "new-cameras")
        declaration = cams / "manifest.yaml"
        declaration.write_text(
            declaration.read_text().replace(
                f"version: {type_manifests()['colmap4d-cams'].version}", "version: 999.0.0"
            )
        )
        publish(cams, registry, "test", publisher_scope="col4d")
    release = publish(PACK, registry, "test")
    destination = tmp_path / "installed"
    message = {
        "missing": "missing Type Pack",
        "hash": "SHA-256",
        "conflict": "conflicting Type Pack",
    }
    with pytest.raises(ValueError, match=message[defect]):
        install(f"{release.name}@{release.version}", [registry], destination, [])
    assert not scan_packs(destination)
    assert not list(destination.rglob(".hololab-install.json"))
