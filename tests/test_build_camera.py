"""CPU checks against Viewer v2 restore, projection and Vista4D's render entry."""

import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from hololab.manifest import load_manifest
from hololab.manifest.render import RenderContext, render_manifest

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "community_packs/build-camera@0.1.0"
VIEWER = ROOT / "hololab/frontend/vendor/ColmapUtil/src"
VIEW = json.loads(
    """{"v":2,"mode":"orbit","pos":[-0.5244435776696551,-1.1719507997498673,0.6088405728931664],"up":[0.03559427610486218,0.935893285160041,0.3504808215878823],"yaw":2.2053845445236524,"pitch":-0.15236738979753103,"cameraFrame":{"up":[0.03559427610486218,0.935893285160041,0.3504808215878823],"heading":[-0.42507640389578233,-0.30321878509100786,0.8528589679536488],"yaw":-0.48499999999999976,"pitch":0.034999999999999226},"fov":60,"orbitTarget":[-1.4421399843350127,-1.3469370606566589,1.2844172078926048],"orbitRadius":1.1529053196467667}"""
)
ORBIT_CENTER = [-0.5244435776696551, -1.1719507997498673, 0.6088405728931664]
ORBIT_QVEC = [0.8845529052330275, -0.13621472581943808, 0.4341160827379597, 0.10273720368977779]


def load_script(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_pack(tmp_path, **overrides):
    manifest, _ = load_manifest(PACK / "manifest.yaml")
    params = {name: spec.default for name, spec in manifest.params.items()}
    params.update(overrides)
    output = tmp_path / "camera"
    command = render_manifest(
        manifest,
        RenderContext(
            pack_dir=str(PACK),
            params=params,
            outputs={"camera": str(output)},
        ),
    ).shell
    subprocess.run(["bash", "-e", "-c", command], check=True)
    return output


@pytest.fixture(scope="module")
def viewer_reference(tmp_path_factory):
    node = shutil.which("node")
    esbuild = ROOT / "hololab/frontend/node_modules/.bin/esbuild"
    if not node or not esbuild.is_file() or not VIEWER.is_dir():
        pytest.skip("requires initialized ColmapUtil and frontend dependencies")
    source = (VIEWER / "components/visualizer/ColmapVisualizer.jsx").read_text()
    restore = source.split("const applyView = useCallback((view) => {", 1)[1]
    restore = restore.split("}, [cameraFov, setCameraFov, orbitTargetRef, orbitDistanceRef]);", 1)[
        0
    ]
    scratch = tmp_path_factory.mktemp("viewer-camera")
    entry, bundle = scratch / "reference.js", scratch / "reference.cjs"
    entry.write_text(f"""
import {{ readFileSync }} from 'node:fs';
import {{ Camera }} from {json.dumps(str(VIEWER / "HoloEngineRuntime/src/core/utils/Camera.js"))};
import {{ restoreViewerOrientation }} from {json.dumps(str(VIEWER / "viewerCameraFrame.js"))};
import {{ screenToRay }} from {json.dumps(str(VIEWER / "HoloEngineRuntime/src/utils/raycasting.js"))};
const {{view, width, height}} = JSON.parse(readFileSync(0, 'utf8'));
const camera = new Camera({{ width, height }});
const cameraRef = {{current: camera}}, viewMatrixRef = {{}}, orbitTargetRef = {{}};
const orbitDistanceRef = {{current: 1}}, orbitControls = {{orbitTargetDistanceRef: {{}}}};
const cameraFov = undefined;
const setCameraFov = fov => {{ camera.targetVerticalFOV = fov; }};
function applyView(view) {{
{restore}
}}
applyView(view);
const viewMatrix = viewMatrixRef.current;
const projection = camera.projectionMatrix;
const pixels = [[width / 2, height / 2], [width * .7, height * .25]];
const rays = pixels.map(([x,y]) => screenToRay(x,y,viewMatrix,projection,width,height));
console.log(JSON.stringify({{viewMatrix, projection, pixels, rays, center: camera.position}}));
""")
    subprocess.run(
        [str(esbuild), str(entry), "--bundle", "--platform=node", f"--outfile={bundle}"], check=True
    )

    def reference(view, width, height):
        process = subprocess.run(
            [node, str(bundle)],
            check=True,
            text=True,
            capture_output=True,
            input=json.dumps(dict(view=view, width=width, height=height)),
        )
        return json.loads(process.stdout)

    return reference


def test_defaults_and_off_center_intrinsics(tmp_path):
    default = json.loads(run_pack(tmp_path).read_text())
    assert default["params"] == [1000, 1000, 960, 540]
    assert default["qvec"] == [1, 0, 0, 0]
    explicit = json.loads(
        run_pack(
            tmp_path,
            width=31,
            height=17,
            fx=50,
            fy=45,
            cx=15,
            cy=8,
            center_world=[1, 2, 3],
            qvec_wxyz=[0, 0, 0, 4],
        ).read_text()
    )
    assert explicit["params"] == [50, 45, 15, 8]
    assert explicit["tvec"] == [1, 2, -3]


@pytest.mark.parametrize(
    "overrides",
    [
        {"width": 0},
        {"height": 0},
        {"width": 1.5},
        {"fx": 0},
        {"fy": -1},
        {"fx": float("inf")},
        {"qvec_wxyz": [0, 0, 0, 0]},
        {"center_world": [1, 2]},
    ],
)
def test_invalid_camera(overrides):
    build = load_script(PACK / "build_camera.py", "build_camera")
    params = dict(
        width=1920, height=1080, fx=900, fy=900, center_world=[0, 0, 0], qvec_wxyz=[1, 0, 0, 0]
    )
    with pytest.raises(ValueError):
        build.build_camera(**(params | overrides))


@pytest.mark.parametrize(
    "variant",
    [
        "orbit",
        "orbit_stale",
        "fly",
        "pole",
        "past_pole",
        "default_orbit",
        "default_fly",
        "legacy",
    ],
)
def test_viewer_pose_rays_and_projection(tmp_path, viewer_reference, variant):
    np = pytest.importorskip("numpy")
    Rotation = pytest.importorskip("scipy.spatial.transform").Rotation
    view = dict(VIEW)
    if variant == "orbit_stale":
        view.update(pos=[1, 2, 3], yaw=8, pitch=-2)
    if variant in ("fly", "pole", "past_pole", "default_fly"):
        view.update(mode="fps", yaw=8, pitch=-2)
    if variant in ("pole", "past_pole"):
        view["cameraFrame"] = dict(
            view["cameraFrame"], pitch=np.pi / 2 + (0.2 if variant == "past_pole" else 0)
        )
    if variant.startswith("default"):
        view.pop("mode")
    if variant == "default_fly":
        view.pop("orbitTarget")
        view.pop("orbitRadius")
    if variant == "legacy":
        view.pop("cameraFrame")
        view.update(roll=0.4)
    width, height = 1920, 1080
    reference = viewer_reference(view, width, height)
    matrix = np.array(reference["viewMatrix"]).reshape(4, 4).T
    projection = np.array(reference["projection"]).reshape(4, 4).T
    rotation = matrix[:3, :3]
    # Independent focal calculation from the copied vertical FOV.
    focal = height / (2 * np.tan(np.deg2rad(view["fov"]) / 2))
    assert projection[0, 0] * width / 2 == pytest.approx(focal)
    assert -projection[1, 1] * height / 2 == pytest.approx(focal)
    assert np.linalg.det(rotation) == pytest.approx(1)
    x, y, z, w = Rotation.from_matrix(rotation).as_quat()
    orbit = variant in ("orbit", "orbit_stale", "default_orbit")
    camera_path = run_pack(
        tmp_path,
        width=width,
        height=height,
        fx=float(focal),
        fy=float(focal),
        center_world=ORBIT_CENTER if orbit else reference["center"],
        qvec_wxyz=ORBIT_QVEC if orbit else [w, x, y, z],
    )
    camera = json.loads(camera_path.read_text())
    w, x, y, z = camera["qvec"]
    r = Rotation.from_quat([x, y, z, w]).as_matrix()
    t = np.array(camera["tvec"])
    np.testing.assert_allclose(r, rotation, atol=2e-15, rtol=0)
    np.testing.assert_allclose(t, matrix[:3, 3], atol=2e-15, rtol=0)
    center = -r.T @ t
    np.testing.assert_allclose(center, reference["center"], atol=2e-15, rtol=0)
    if orbit:
        np.testing.assert_allclose(
            r @ view["orbitTarget"] + t, [0, 0, view["orbitRadius"]], atol=2e-15, rtol=0
        )
    fx, fy, cx, cy = camera["params"]
    for (u, v), ray in zip(reference["pixels"], reference["rays"], strict=True):
        direction = r.T @ [(u - cx) / fx, (v - cy) / fy, 1]
        direction /= np.linalg.norm(direction)
        np.testing.assert_allclose(direction, ray["direction"], atol=2e-15)
        np.testing.assert_allclose(center, ray["origin"], atol=2e-15)
        world = np.array(ray["origin"]) + 3 * np.array(ray["direction"])
        camera_xyz = r @ world + t
        assert camera_xyz[2] > 0
        clip = projection @ matrix @ [*world, 1]
        viewer_pixel = [(1 + clip[0] / clip[3]) * width / 2, (1 - clip[1] / clip[3]) * height / 2]
        colmap_pixel = [
            fx * camera_xyz[0] / camera_xyz[2] + cx,
            fy * camera_xyz[1] / camera_xyz[2] + cy,
        ]
        np.testing.assert_allclose(colmap_pixel, viewer_pixel, atol=1e-10, rtol=0)
    if variant == "orbit":
        check_renderer(tmp_path, camera_path, center, reference, camera)


def check_renderer(tmp_path, camera_path, center, reference, camera):
    np = pytest.importorskip("numpy")
    colmap4d = pytest.importorskip("colmap4d")
    pytest.importorskip("torch")
    image = pytest.importorskip("PIL.Image")
    renderer_path = ROOT.parent / "packages/Vista4D/packs/colmap4d-render-video@0.3.0/run.py"
    if not renderer_path.is_file():
        pytest.skip("requires the Vista4D checkout alongside HoloLab")
    repeat = load_script(
        ROOT / "community_packs/repeat-into-4d@0.2.0/repeat_into_4d.py", "repeat_camera"
    )
    renderer = load_script(renderer_path, "render_camera")
    from colmap4d import colmap_io, sidecar

    assert repeat.load_camera(camera_path) == camera
    points = tmp_path / "points"
    points.mkdir()
    (points / "time_meta.json").write_text(
        json.dumps(
            dict(
                colmap4d_spec="1.0",
                time_unit="ns",
                time_convention="mid_exposure",
                clock_domain="test",
            )
        )
    )
    colmap4d.write_times_bin(points / "times.bin", {1: 42})
    timed = tmp_path / "timed"
    assert repeat.repeat(camera_path, points, timed) == 1
    world = center + 3 * np.array(reference["rays"][1]["direction"])
    colmap_io.write_points3D_bin(
        points / "points3D.bin",
        {
            1: colmap_io.Point3D(1, world.tolist(), [255, 0, 0], 0.0, []),
        },
    )
    sidecar.write_points_t_bin(points / "points_t.bin", {1: 42})
    out = tmp_path / "rendered"
    renderer.run(
        dict(
            inputs={"4d_cams": str(timed), "4d_points": str(points)},
            outputs={"4d_images": str(out)},
            params=dict(device="cpu", width=96, height=54),
        )
    )
    rendered_pose = colmap_io.read_images_bin(out / "images.bin")[1]
    assert rendered_pose.qvec == camera["qvec"] and rendered_pose.tvec == camera["tvec"]
    with image.open(out / "images" / rendered_pose.name) as png:
        red = np.argwhere(np.asarray(png)[:, :, 0] > 0)
        assert len(red) > 0
        np.testing.assert_allclose(red.mean(axis=0), [54 * 0.25, 96 * 0.7], atol=1, rtol=0)
