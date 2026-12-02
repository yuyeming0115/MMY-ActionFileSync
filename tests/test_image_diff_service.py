from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from services.image_diff_service import build_diff_overlay, detect_changed_frame_flags


class ImageDiffServiceTests(unittest.TestCase):
    def test_identical_images_report_same_without_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            left = root / "left.png"
            right = root / "right.png"
            img = Image.new("RGBA", (32, 32), (20, 40, 80, 255))
            img.save(left)
            img.save(right)

            overlay, analysis = build_diff_overlay(str(left), str(right))
            self.assertIsNone(overlay)
            self.assertFalse(analysis.has_diff)
            self.assertEqual(analysis.status, "same")
            self.assertIsNone(analysis.bbox)
            self.assertEqual(analysis.changed_ratio, 0.0)

    def test_changed_region_builds_overlay_with_exact_bbox_and_highlight(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            left = root / "left.png"
            right = root / "right.png"

            base = Image.new("RGBA", (40, 40), (30, 30, 30, 255))
            base.save(right)

            modified = base.copy()
            ImageDraw.Draw(modified).rectangle((10, 12, 19, 21), fill=(255, 255, 255, 255))
            modified.save(left)

            overlay, analysis = build_diff_overlay(str(left), str(right))
            self.assertIsNotNone(overlay)
            assert overlay is not None
            self.assertTrue(analysis.has_diff)
            self.assertEqual(analysis.status, "changed")
            self.assertEqual(analysis.bbox, (10, 12, 20, 22))
            self.assertAlmostEqual(analysis.changed_ratio, 100 / 1600, places=4)
            # 差异区域内像素应被染成高亮橙色，未变化区域仍为压暗底图
            highlight_pixel = overlay.getpixel((15, 15))
            unchanged_pixel = overlay.getpixel((2, 2))
            self.assertGreater(highlight_pixel[0], highlight_pixel[2])
            self.assertLess(unchanged_pixel[0], 30)

    def test_size_mismatch_and_missing_side_handled_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            left = root / "left.png"
            right = root / "right.png"
            Image.new("RGBA", (32, 32), (200, 50, 50, 255)).save(left)
            Image.new("RGBA", (24, 24), (200, 50, 50, 255)).save(right)

            overlay, analysis = build_diff_overlay(str(left), str(right))
            self.assertIsNotNone(overlay)
            assert overlay is not None
            self.assertTrue(analysis.has_diff)
            self.assertEqual(analysis.status, "size_mismatch")
            self.assertEqual(overlay.size, (32, 32))
            self.assertEqual(analysis.left_size, (32, 32))
            self.assertEqual(analysis.right_size, (24, 24))

            none_overlay, left_only = build_diff_overlay(str(left), None)
            self.assertIsNone(none_overlay)
            self.assertTrue(left_only.has_diff)
            self.assertEqual(left_only.status, "left_only")

    def test_detect_changed_frame_flags_marks_only_changed_and_extra_frames(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            l_dir = root / "left"
            r_dir = root / "right"
            l_dir.mkdir()
            r_dir.mkdir()

            left_paths: list[str] = []
            right_paths: list[str] = []
            for idx in range(1, 5):
                lp = l_dir / f"a_{idx:03d}.png"
                Image.new("RGBA", (16, 16), (40, 40, 40, 255)).save(lp)
                left_paths.append(str(lp))
                if idx <= 3:
                    rp = r_dir / f"a_{idx:03d}.png"
                    color = (220, 40, 40, 255) if idx == 2 else (40, 40, 40, 255)
                    Image.new("RGBA", (16, 16), color).save(rp)
                    right_paths.append(str(rp))

            self.assertEqual(
                detect_changed_frame_flags(left_paths, right_paths),
                [False, True, False, True],
            )


if __name__ == "__main__":
    unittest.main()
