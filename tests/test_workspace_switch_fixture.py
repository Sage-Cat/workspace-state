"""The workspace-switch fixture must write a lifecycle configuration that wsctl accepts."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent / "integration"))
import workspace_switch_fixture as fixture  # noqa: E402
from workspace_state.lifecycle_store import load_config  # noqa: E402

POLICY = 'version=1\nenabled=false\n[workspaces.one]\nname="One"\n'


class ConfigWriteTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "lifecycle.toml"
        self.addCleanup(os.umask, os.umask(0o002))

    def test_new_config_is_accepted_under_a_group_writable_umask(self):
        fixture._write_config(self.path, POLICY)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertFalse(load_config(self.path).enabled)

    def test_rewriting_a_group_writable_config_makes_it_private(self):
        self.path.write_text(POLICY)
        self.path.chmod(0o664)
        fixture._write_config(self.path, POLICY.replace("enabled=false", "enabled=true"))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(load_config(self.path).enabled)


if __name__ == "__main__":
    unittest.main()
