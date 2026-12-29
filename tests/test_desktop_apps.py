import io
import os
from pathlib import Path
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from unittest.mock import patch

from workspace_state import social_apps as social, storage
from workspace_state.util import CommandError


CONFIG = '''[[apps]]
id = "notes"
label = "Notes"
aliases = ["org.example.Notes", "notes-window"]
desktop_ids = ["org.example.Notes"]
executables = ["notes-bin"]
'''


def placement():
    return {
        "workspace": 1, "workspace_name": "Work", "monitor": 0,
        "monitor_identity": {"connector": "DP-1"},
        "monitor_intent": {"connector": "DP-1"},
        "monitor_geometry": {"x": 0, "y": 0, "width": 1920, "height": 1080},
        "geometry": {"x": 0, "y": 0, "width": 800, "height": 600},
        "geometry_relative": {"x": 0, "y": 0, "width": 800, "height": 600},
        "state": "normal",
    }


def records():
    return {app.id: {"running": False, "mode": "stopped", "windows": []} for app in social.APPS}


class DesktopAppTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_DATA_HOME": str(self.root / "data"),
            "XDG_DATA_DIRS": str(self.root / "system-data"),
        }))
        self.stack.enter_context(redirect_stdout(io.StringIO()))
        self.path = self.root / "config/workspace-state/desktop-apps.toml"
        self.path.parent.mkdir(parents=True)

    def configure(self, contents=CONFIG):
        self.path.write_text(contents)

    def test_configuration_is_optional_and_read_for_each_operation(self):
        self.assertEqual(social.configured_apps(), (*social.APPS, *social.DEFAULT_APPS))
        self.configure()
        app = social.configured_apps()[-1]
        self.assertEqual(app.id, "notes")
        self.assertEqual(app.aliases, ("org.example.notes", "notes-window"))
        self.assertEqual(app.desktop_ids, ("org.example.Notes",))
        self.path.unlink()
        self.assertEqual(social.configured_apps(), (*social.APPS, *social.DEFAULT_APPS))

    def test_custom_app_capture_uses_exact_window_and_executable_identity(self):
        self.configure()
        shell = {"available": True, "workspaces": [{"index": 1, "name": "Work"}],
                 "windows": [dict(placement(), id=4, app_ids=["org.example.Notes"])]}
        with patch.object(social, "running_apps", return_value=set()):
            saved = social.capture_social_apps(shell, frozenset({4}))
        self.assertEqual(saved["notes"], {"running": True, "mode": "windowed", "_native_window_count": 1,
                                          "windows": [{**placement(), "_native_id": 4}]})
        proc = self.root / "proc"
        executable = self.root / "notes-bin"
        executable.touch()
        process = proc / "1234"
        process.mkdir(parents=True)
        (process / "exe").symlink_to(executable)
        self.assertEqual(social.running_apps(proc), {"notes"})

    def test_validation_does_not_depend_on_local_configuration(self):
        saved = records()
        saved["notes"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        self.configure("malformed = [")
        storage.validate({"sessions": [], "social_apps": saved})
        saved["../command"] = saved.pop("notes")
        with self.assertRaisesRegex(ValueError, "valid extra app identifiers"):
            social.validate_social_apps(saved)

    def test_invalid_or_overlapping_configuration_fails_clearly(self):
        cases = {
            "malformed TOML": "apps = [",
            "unexpected root": "shell = 'command'\n",
            "missing field": CONFIG.replace('executables = ["notes-bin"]\n', ""),
            "unsafe id": CONFIG.replace('id = "notes"', 'id = "../notes"'),
            "empty label": CONFIG.replace('label = "Notes"', 'label = " "'),
            "empty aliases": CONFIG.replace('["org.example.Notes", "notes-window"]', "[]"),
            "unsafe desktop id": CONFIG.replace('desktop_ids = ["org.example.Notes"]', 'desktop_ids = ["/tmp/notes"]'),
            "desktop command": CONFIG.replace('desktop_ids = ["org.example.Notes"]', 'desktop_ids = ["notes;touch x"]'),
            "desktop suffix": CONFIG.replace('desktop_ids = ["org.example.Notes"]', 'desktop_ids = ["notes.desktop"]'),
            "unsafe executable": CONFIG.replace('["notes-bin"]', '["/tmp/notes-bin"]'),
            "duplicate aliases": CONFIG.replace('"notes-window"', '"ORG.EXAMPLE.NOTES"'),
            "builtin id": CONFIG.replace('id = "notes"', 'id = "slack"'),
            "builtin alias": CONFIG.replace('"notes-window"', '"Slack"'),
            "builtin executable": CONFIG.replace('["notes-bin"]', '["discord"]'),
            "duplicate app": CONFIG + CONFIG,
            "overlapping custom apps": CONFIG + CONFIG.replace('id = "notes"', 'id = "other-notes"'),
        }
        for case, contents in cases.items():
            with self.subTest(case=case):
                self.configure(contents)
                with self.assertRaisesRegex(CommandError, "desktop app configuration"):
                    social.configured_apps()


if __name__ == "__main__":
    unittest.main()
