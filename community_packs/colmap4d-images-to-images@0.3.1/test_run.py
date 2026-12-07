import errno
import json
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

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

    def test_order_and_output_format_are_independent(self):
        for order, expected in (("time", [2, 1]), ("image_id", [1, 2])):
            for fmt in ("source", "png"):
                with self.subTest(order=order, fmt=fmt):
                    paths = self.execute({"order": order, "output_format": fmt})
                    for path, i in zip(paths, expected, strict=True):
                        original = self.source / "images" / f"{i}.jpg"
                        if fmt == "source":
                            self.assertTrue(path.samefile(original))
                        else:
                            self.assertEqual(path.suffix, ".png")
                            with Image.open(path) as image:
                                self.assertEqual((image.format, image.mode), ("PNG", "RGB"))
                                self.assertEqual(
                                    image.getpixel((0, 0)), ((30 if i == 1 else 200),) * 3
                                )
                    shutil.rmtree(self.root / "out")

    def test_default_mixed_formats_suffixes_and_ties_with_copy_fallback(self):
        (self.source / "images/1.jpg").rename(self.source / "images/1.JPEG")
        names = {1: "1.JPEG", 2: "2.jpg", 3: "upper.PNG", 4: "wrong.jpg", 5: "unknown"}
        for name, fmt in (("upper.PNG", "PNG"), ("wrong.jpg", "GIF"), ("unknown", "WEBP")):
            Image.new("RGB", (8, 8), "red").save(self.source / "images" / name, format=fmt)
        (self.source / "image_names.json").write_text(json.dumps(names))
        sidecar.write_times_bin(self.source / "times.bin", {1: 80, 2: 40, 3: 40, 4: 70, 5: 70})
        with patch("timed.os.link", side_effect=OSError(errno.EXDEV, "cross-device")):
            paths = self.execute({})
        self.assertEqual([p.suffix for p in paths], [".jpg", ".png", ".gif", ".webp", ".jpeg"])
        for path, i in zip(paths, [2, 3, 4, 5, 1], strict=True):
            original = self.source / "images" / names[i]
            self.assertEqual(path.read_bytes(), original.read_bytes())
            self.assertFalse(path.is_symlink() or path.samefile(original))

    def test_escaping_links_and_multiframe_images_are_rejected(self):
        source = self.source / "images/2.jpg"
        outside = self.root / "outside.jpg"
        source.rename(outside)
        source.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "escapes images/"):
            self.execute({})
        source.unlink()
        frames = [Image.new("RGB", (4, 4), c) for c in ("red", "blue")]
        frames[0].save(source, format="GIF", save_all=True, append_images=frames[1:])
        with self.assertRaisesRegex(ValueError, "single-frame"):
            self.execute({"output_format": "png"})
        self.assertFalse((self.root / "out").exists())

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
