import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from colmap4d import sidecar
from PIL import Image
from run import run


class ConverterTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.source = self.root / "source"
        (self.source / "images").mkdir(parents=True)
        for i, v in [(1, 30), (2, 200)]:
            Image.new("L", (8, 8), v).save(self.source / "images" / f"{i}.jpg")
        (self.source / "image_names.json").write_text(json.dumps({1: "1.jpg", 2: "2.jpg"}))
        sidecar.write_times_bin(self.source / "times.bin", {1: 80, 2: 40})

    def execute(self, params):
        out = self.root / "out"
        run(
            dict(
                inputs=dict(timed_images=str(self.source)),
                outputs=dict(images=str(out)),
                params=params,
            )
        )
        return sorted(out.iterdir())

    def test_default_preserves_time_order_rgb_png(self):
        paths = self.execute({})
        self.assertEqual([p.suffix for p in paths], [".png", ".png"])
        with Image.open(paths[0]) as image:
            self.assertEqual(image.getpixel((0, 0)), (200, 200, 200))

    def test_image_ids_override_time_order_preserving_jpeg(self):
        result = self.execute({"order": "image_id", "axis_labels": ["cam"]})
        self.assertTrue(result[0].samefile(self.source / "images/1.jpg"))
        self.assertTrue(result[1].samefile(self.source / "images/2.jpg"))

    def test_axis_count_and_missing_files(self):
        for value in ([], ["a", "b"], [""], "cam"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "exactly one"):
                self.execute({"axis_labels": value})
        (self.source / "images/2.jpg").unlink()
        with self.assertRaises(OSError):
            self.execute({"order": "image_id"})
        self.assertFalse((self.root / "out").exists())

    def test_rig_mode_rejects_image_without_time(self):
        sidecar.write_times_bin(self.source / "times.bin", {1: 80})
        with self.assertRaisesRegex(ValueError, "IDs must match"):
            self.execute({"order": "image_id"})
        self.assertFalse((self.root / "out").exists())


if __name__ == "__main__":
    unittest.main()
