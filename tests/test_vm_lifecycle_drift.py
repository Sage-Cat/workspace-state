"""The real drift test may only close a known synthetic file-manager window."""
from pathlib import Path
from contextlib import contextmanager
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent / "integration"))
from lifecycle_drift_witness import safe_location  # noqa: E402
import lifecycle_drift_witness as drift  # noqa: E402
from lifecycle_matrix_witness import MatrixFailure, require  # noqa: E402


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

    def test_native_drift_capture_shares_checkpoint_lock_and_preserves_checkpoint(self):
        locked = False
        workspace = SimpleNamespace(name="Fixture")
        shell = {"enable_epoch": "epoch", "workspaces": [{"name": "Fixture"}]}
        state = {"desired": "active", "observed": "active", "phase": "idle", "windows": 1, "runtime": []}
        snapshot = {"native_ids": [42]}
        busy = type("StateBusy", (RuntimeError,), {})

        @contextmanager
        def capture_lock(*, timeout):
            nonlocal locked
            self.assertEqual(timeout, 15)
            self.assertFalse(locked)
            locked = True
            try:
                yield
            finally:
                locked = False

        def capture(names):
            self.assertTrue(locked)
            self.assertEqual(names, ["Fixture"])
            return {"Fixture": snapshot}, {}

        def shell_capture():
            self.assertFalse(locked)
            return shell

        matrix = SimpleNamespace(
            settle=Mock(return_value=({"current_profile": "profile"}, {"fixture": state})),
            desktop=SimpleNamespace(capture_shell=shell_capture), check_monitors=Mock(), epoch="epoch",
            config=SimpleNamespace(workspaces={"fixture": workspace}),
            manifest={"workspaces": {"fixture": {"window_kinds": {"nemo": 1, "chrome": 1}, "runtime_ids": []}}},
            recipe_for=Mock(return_value={}), check_archive=Mock(),
            store=SimpleNamespace(read=Mock(return_value={"checkpoint": "saved"})),
            storage=SimpleNamespace(capture_lock=capture_lock, StateBusy=busy),
            session=SimpleNamespace(capture_workspaces=Mock(side_effect=capture)),
            switch=SimpleNamespace(_native_ids=lambda value: value["native_ids"]),
            native_witnesses=Mock(return_value=[[42]]),
        )
        arguments = (matrix, {"fixture": "active"}, "fixture", "saved", {"fixture": {}}, "profile")
        with patch.object(drift, "require", require, create=True), patch.object(drift, "MatrixFailure", MatrixFailure, create=True):
            self.assertEqual(drift.drift_state(*arguments), (shell, {"fixture": snapshot}, {"fixture": [[42]]}))
            self.assertFalse(locked)
            matrix.store.read.side_effect = [{"checkpoint": "saved"}, {"checkpoint": "changed"}]
            with self.assertRaisesRegex(MatrixFailure, "overwritten during capture"):
                drift.drift_state(*arguments)
            matrix.store.read.side_effect = None
            matrix.storage.capture_lock = Mock(side_effect=busy())
            matrix.session.capture_workspaces.reset_mock()
            with self.assertRaisesRegex(MatrixFailure, "capture lock busy"):
                drift.drift_state(*arguments)
            matrix.session.capture_workspaces.assert_not_called()


if __name__ == "__main__":
    unittest.main()
