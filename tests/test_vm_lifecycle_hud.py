"""Fail-closed workspace pill detection when full-panel OCR misses a label."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

try:
    from PIL import Image, ImageDraw
except ImportError:
    raise unittest.SkipTest("Optional VM screenshot dependency Pillow is unavailable")

sys.path.insert(0, str(Path(__file__).resolve().parent / "integration"))
import run_vm_lifecycle_hud as hud


class WorkspacePillTests(unittest.TestCase):
    def banner(self, *, duplicate=False):
        image = Image.new("RGB", (480, 36), (20, 20, 20))
        draw = ImageDraw.Draw(image)
        # Synthetic bright components have the geometry of the dark Overview
        # indicator and its separate workspace label; the OCR itself is mocked.
        for left, right in ((15, 40), (47, 52), (60, 65), (73, 78), (108, 138)):
            draw.rectangle((left, 10, right, 21), fill=(215, 215, 215))
        if duplicate:
            draw.rectangle((220, 10, 250, 21), fill=(215, 215, 215))
        return image

    @staticmethod
    def read_text(image, *, psm=7, words=False, threshold=None):
        if words:
            return []  # The original wide-panel OCR loses the label.
        return "Main" if image.width == 37 else "dots"

    def test_missing_wide_ocr_uses_isolated_label_at_observed_position(self):
        with patch.object(hud, "ocr", side_effect=self.read_text) as read:
            self.assertEqual(hud.locate_workspace_pill(self.banner(), "Main", ["Main", "Gaming"]),
                             (123, 16))
        self.assertGreater(read.call_count, 1)

    def test_multiple_distinct_matches_are_rejected(self):
        with patch.object(hud, "ocr", side_effect=self.read_text):
            with self.assertRaisesRegex(hud.ObservationError, "Cannot uniquely locate"):
                hud.locate_workspace_pill(self.banner(duplicate=True), "Main", ["Main", "Gaming"])

    def test_other_configured_label_does_not_authorize_click(self):
        with patch.object(hud, "ocr", side_effect=self.read_text):
            with self.assertRaisesRegex(hud.ObservationError, "Cannot uniquely locate"):
                hud.locate_workspace_pill(self.banner(), "Gaming", ["Main", "Gaming"])
