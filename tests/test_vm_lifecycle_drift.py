"""The real drift test may only close a known synthetic file-manager window."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent / "integration"))
from lifecycle_drift_witness import safe_location  # noqa: E402


class DriftFixtureTests(unittest.TestCase):
    def test_only_local_resolved_locations_inside_fixture_are_allowed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / "fixture"
            fixture.mkdir()
            nested = fixture / "notes"
            nested.mkdir()
            unrelated = root / "unrelated"
            unrelated.mkdir()
            link = fixture / "outside"
            link.symlink_to(unrelated, target_is_directory=True)
            self.assertTrue(safe_location(nested.as_uri(), fixture))
            for uri in (unrelated.as_uri(), link.as_uri(), "https://example.test/",
                        "file://other-host/fixture", nested.as_uri() + "?query"):
                with self.subTest(uri=uri):
                    self.assertFalse(safe_location(uri, fixture))


if __name__ == "__main__":
    unittest.main()
