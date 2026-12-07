import json
import tempfile
import unittest
from pathlib import Path

from colmap4d import colmap_io as cio
from colmap4d import load_model_view, sidecar
from trim import trim


def rig_fixture(source):
    sparse = source / "sparse/0"
    sparse.mkdir(parents=True)
    cameras = {1: cio.Camera(1, "PINHOLE", 2, 2, [2, 2, 1, 1])}
    images, times, points, devices, groups = {}, {}, {}, {}, []
    # Deliberately order exposures independently of group and member position.
    for group, stamps in enumerate(((100, 101), (300, 301), (200, 201))):
        members = []
        for pos, stamp in reversed(list(enumerate(stamps))):
            cap = f"device-{pos}"
            iid = group * 2 + pos + 1
            name = f"{group:08d}/cam{pos:04d}.jpg"
            pixel = source / "images" / name
            pixel.parent.mkdir(parents=True, exist_ok=True)
            pixel.write_bytes(b"pixel")
            images[iid] = cio.Image(iid, name, 1, [1, 0, 0, 0], [0, 0, 0], [], [])
            times[iid] = stamp
            devices[cap] = dict(alias=cap, position=pos, shared_calibration_camera_id=1)
            members.append(dict(position=pos, image_id=pos + 1, capId=cap, alias=cap))
        pid = group + 1
        points[pid] = cio.Point3D(pid, [0, 0, 1], [1, 2, 3], -1, [])
        groups.append(
            dict(
                group=group,
                grid_index=group + 5,
                first_point_id=pid,
                points=1,
                input_observations_checked=False,
                rig_members=members,
            )
        )
    cio.write_cameras_bin(sparse / "cameras.bin", cameras)
    cio.write_images_bin(sparse / "images.bin", images)
    cio.write_points3D_bin(sparse / "points3D.bin", points)
    sidecar.write_times_bin(sparse / "times.bin", times)
    sidecar.write_time_meta(
        sparse / "time_meta.json",
        dict(
            colmap4d_spec="1.0",
            time_unit="ns",
            time_convention="mid_exposure",
            clock_domain="source",
            devices=devices,
            initialization_point_time=dict(
                source="none",
                semantics="temporally_unbounded",
                group_provenance="rig_groups.json",
                output_tracks="empty",
            ),
        ),
    )
    (source / "rig_groups.json").write_text(json.dumps(groups))
    return sparse, groups


class RigTrimTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source"
        self.output = self.root / "output"
        self.sparse, self.groups = rig_fixture(self.source)

    def test_complete_groups_and_retrim(self):
        trim(self.source, self.output, 100, 202)
        dest = self.output / "sparse/0"
        self.assertEqual(
            sidecar.read_times_bin(dest / "times.bin"), {1: 100, 2: 101, 5: 200, 6: 201}
        )
        self.assertEqual(
            (dest / "time_meta.json").read_bytes(), (self.sparse / "time_meta.json").read_bytes()
        )
        self.assertFalse((dest / "points_t.bin").exists())
        points = cio.read_points3D_bin(dest / "points3D.bin")
        self.assertEqual(set(points), {1, 3})
        self.assertTrue(all(p.error == -1 and not p.track for p in points.values()))
        self.assertEqual(
            json.loads((self.output / "rig_groups.json").read_text()),
            [self.groups[0], self.groups[2]],
        )
        load_model_view(dest)
        self.assertEqual(trim(self.output, self.root / "again", 200, -1)["points"], 1)

    def test_partial_group(self):
        self.reject("cuts rig group 0", 101, 202)

    def test_missing_contract(self):
        p = self.sparse / "time_meta.json"
        meta = sidecar.read_time_meta(p)
        del meta["initialization_point_time"]
        sidecar.write_time_meta(p, meta)
        self.reject("explicit trackless rig")

    def test_wrong_member_mapping(self):
        self.groups[0]["rig_members"][0]["image_id"] = 1
        (self.source / "rig_groups.json").write_text(json.dumps(self.groups))
        self.reject("Invalid rig member identity")

    def test_wrong_point_range(self):
        self.groups[2]["first_point_id"] = 2
        (self.source / "rig_groups.json").write_text(json.dumps(self.groups))
        self.reject("Invalid point ID range")

    def test_bad_unselected_record(self):
        points = cio.read_points3D_bin(self.sparse / "points3D.bin")
        points[2].error = 0
        cio.write_points3D_bin(self.sparse / "points3D.bin", points)
        self.reject("error or track differs")

    def reject(self, message, start=100, end=202):
        with self.assertRaisesRegex(ValueError, message):
            trim(self.source, self.output, start, end)
        self.assertFalse(self.output.exists())
