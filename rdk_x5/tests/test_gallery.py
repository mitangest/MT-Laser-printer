import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
from mt_laser_device import gallery as gallery_module


class GalleryTests(unittest.TestCase):
    def test_index_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / "shot.jpg"
            image.write_bytes(b"\xff\xd8fake\xff\xd9")
            gallery = gallery_module.Gallery(root=root, binary="not-an-ffmpeg-binary")
            item = gallery.add(image, kind="snapshot", tag="manual")
            self.assertEqual(gallery.listing()[0]["id"], item["id"])
            self.assertEqual(gallery.listing()[0]["kind"], "snapshot")
            reloaded = gallery_module.Gallery(root=root, binary="not-an-ffmpeg-binary")
            self.assertEqual(len(reloaded.listing()), 1)
            self.assertIsNotNone(reloaded.get(item["id"]))

    def test_broken_index_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.mkdir(parents=True, exist_ok=True)
            (root / "library.json").write_text("{ not json", encoding="utf-8")
            gallery = gallery_module.Gallery(root=root, binary="not-an-ffmpeg-binary")
            self.assertEqual(gallery.listing(), [])

    def test_missing_id_returns_none(self):
        with tempfile.TemporaryDirectory() as directory:
            gallery = gallery_module.Gallery(root=Path(directory), binary="not-an-ffmpeg-binary")
            self.assertIsNone(gallery.get("nothing"))


if __name__ == "__main__":
    unittest.main()
