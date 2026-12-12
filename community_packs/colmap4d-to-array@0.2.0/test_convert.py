import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import colmap4d
import convert
from colmap4d import colmap_io as cio
from PIL import Image


def fixture(root, *, with_alpha=False):
    s = root / "sparse/0"
    s.mkdir(parents=True)
    (root / "images").mkdir()
    cio.write_cameras_bin(s / "cameras.bin", {1: cio.Camera(1, "PINHOLE", 4, 4, [4, 4, 2, 2])})
    imgs, pts, ts, pt = {}, {}, {}, {}
    for i, t in [(1, 10**18), (2, 10**18), (3, 10**18 + 100)]:
        imgs[i] = cio.Image(i, f"{i}.png", 1, [1, 0, 0, 0], [0, 0, 0], [(1.0, 1.0)], [i * 10])
        pts[i * 10] = cio.Point3D(i * 10, [i, 0, 2], [255, 0, 0], 0, [(i, 0)])
        ts[i] = t
        pt[i * 10] = t
        mode = "RGBA" if with_alpha else "RGB"
        color = (10 * i, 20 * i, 30 * i, 50 * i) if with_alpha else (10 * i, 20 * i, 30 * i)
        Image.new(mode, (4, 4), color).save(root / "images" / f"{i}.png")
    cio.write_images_bin(s / "images.bin", imgs)
    cio.write_points3D_bin(s / "points3D.bin", pts)
    colmap4d.write_times_bin(s / "times.bin", ts)
    colmap4d.write_points_t_bin(s / "points_t.bin", pt)
    colmap4d.write_time_meta(
        s / "time_meta.json",
        dict(
            colmap4d_spec="1.0",
            time_unit="ns",
            time_convention="mid_exposure",
            points_t_method="track_centroid",
            clock_domain="test",
        ),
    )


class Conversion(unittest.TestCase):
    def test_roundtrip_alpha_and_real_builtin_slice(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source = root / "source"
            fixture(source, with_alpha=True)
            r = convert.to_array(source, root / "arr")
            self.assertEqual(r["groups"], 2)
            for p in (root / "arr").iterdir():
                if p.is_dir():
                    convert.validate(p)
                    self.assertTrue((p / convert.SIDECAR).is_file())
            convert.from_array(root / "arr", root / "restored")
            for stem in ["cameras", "images", "points3D", "times", "points_t"]:
                self.assertEqual(
                    (source / f"sparse/0/{stem}.bin").read_bytes(),
                    (root / f"restored/sparse/0/{stem}.bin").read_bytes(),
                )
            for i in (1, 2, 3):
                self.assertEqual(
                    (source / f"images/{i}.png").read_bytes(),
                    (root / f"restored/images/{i}.png").read_bytes(),
                )
            repo = Path(__file__).resolve().parents[2]
            subprocess.run(
                [
                    sys.executable,
                    str(repo / "hololab/builtin_packs/slice@0.1.0/slice.py"),
                    "--input",
                    str(root / "arr"),
                    "--output",
                    str(root / "slice"),
                    "--start",
                    "0",
                    "--end",
                    "1",
                    "--step",
                    "1",
                ],
                check=True,
            )
            out = convert.from_array(root / "slice", root / "subset")
            self.assertEqual(out["points"], 2)
            self.assertEqual(out["images"], 2)
            shutil.rmtree(source)
            shutil.rmtree(root / "arr")
            shutil.rmtree(root / "slice")
            convert.validate(root / "subset")

    def test_duplicate_selection_deduplicates_by_id_not_time(self):
        with tempfile.TemporaryDirectory() as d:
            r = Path(d)
            fixture(r / "source")
            convert.to_array(r / "source", r / "arr")
            shutil.copytree(r / "arr/p_0000000000000000", r / "arr/duplicate")
            self.assertEqual(convert.from_array(r / "arr", r / "out")["points"], 3)

    def test_modified_missing_or_legacy_provenance_rejected(self):
        for mutation in ["provenance", "legacy", "content", "clock"]:
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as d:
                r = Path(d)
                fixture(r / "source")
                convert.to_array(r / "source", r / "arr")
                leaf = r / "arr/p_0000000000000000"
                if mutation == "provenance":
                    (leaf / convert.SIDECAR).unlink()
                elif mutation == "legacy":
                    (leaf / convert.SIDECAR).rename(leaf / ".legacy-provenance.json")
                elif mutation == "content":
                    (leaf / "images/1.png").write_bytes(b"bad")
                else:
                    p = leaf / "sparse/0/time_meta.json"
                    m = json.loads(p.read_text())
                    m["clock_domain"] = "other"
                    p.write_text(json.dumps(m))
                    e = json.loads((leaf / convert.SIDECAR).read_text())
                    e["files"] = convert.files_digest(leaf)
                    (leaf / convert.SIDECAR).write_text(json.dumps(e))
                with self.assertRaises((ValueError, FileNotFoundError)):
                    convert.from_array(r / "arr", r / "out")


if __name__ == "__main__":
    unittest.main()
