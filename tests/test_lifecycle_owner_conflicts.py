from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from workspace_state import lifecycle
from workspace_state.lifecycle_store import Configuration, StateError
from workspace_state.steps import Critical


class ActivityOwnerTests(TestCase):
    def test_only_running_managed_mode_allows_compact_layout(self):
        with TemporaryDirectory() as directory, patch.dict(
            "os.environ", {"XDG_CONFIG_HOME": directory, "XDG_DATA_HOME": directory}
        ), patch.object(lifecycle.subprocess, "run", return_value=Mock(returncode=1)):
            for reply, allowed in (
                ('(\'{"version":1,"managed_mode":true}\',)', True),
                ('(\'{"version":1,"managed_mode":false}\',)', False),
                ('(\'{"version":2,"managed_mode":true}\',)', False),
                ('(\'{"version":1,"managed_mode":"true"}\',)', False),
                ('invalid reply', False),
                (None, False),
            ):
                with self.subTest(reply=reply):
                    def read(argv):
                        if argv[0].endswith("systemctl"):
                            return "Id=a.service\nActiveState=inactive\nUnitFileState=linked\nJob=\n"
                        if argv[0].endswith("gnome-extensions"):
                            return "activity-workspaces@sagecat.local\n"
                        if reply is None:
                            raise StateError("no running service")
                        return reply

                    with patch.object(lifecycle, "_read_command", side_effect=read):
                        compact = lifecycle.owner_conflicts(compact_workspaces=True)
                        self.assertEqual(not compact, allowed)
                        if not allowed:
                            self.assertIn("Activity Workspaces owns", compact[0])
                        self.assertEqual(lifecycle.owner_conflicts(), [])

    def test_an_overview_that_gnome_turned_off_owns_nothing(self):
        """The locked screen turns it off, and it stays in the list of enabled extensions."""
        def read(argv):
            if argv[0].endswith("systemctl"):
                return "Id=a.service\nActiveState=inactive\nUnitFileState=linked\nJob=\n"
            if argv[0].endswith("gnome-extensions"):
                return "activity-workspaces@sagecat.local\n" if "--enabled" in argv else ""
            raise StateError("no running service")

        with TemporaryDirectory() as directory, patch.dict(
            "os.environ", {"XDG_CONFIG_HOME": directory, "XDG_DATA_HOME": directory}
        ), patch.object(lifecycle.subprocess, "run", return_value=Mock(returncode=1)), \
                patch.object(lifecycle, "_read_command", side_effect=read):
            self.assertEqual([], lifecycle.owner_conflicts(compact_workspaces=True))

    def test_every_competing_owner_is_named(self):
        with TemporaryDirectory() as directory, patch.dict(
            "os.environ", {"XDG_CONFIG_HOME": directory, "XDG_DATA_HOME": directory}
        ), patch.object(lifecycle.subprocess, "run", return_value=Mock(returncode=0, stdout="on\n")):
            for name, text in (("autostart/awsm.desktop", "Exec=awsm\n"), ("autostart/old-awsm.desktop", "Hidden=true\n"),
                               ("applications/google-chrome.desktop", "Exec=chrome --restore-last-session\n")):
                file = Path(directory) / name
                file.parent.mkdir(exist_ok=True)
                file.write_text(text)
            units = "\n".join(("Id=one.timer\nActiveState=active\nUnitFileState=linked\nJob=\n",
                               "Id=two.service\nActiveState=inactive\nUnitFileState=enabled\nJob=\n",
                               "Id=three.service\nActiveState=inactive\nUnitFileState=\nJob=\n"))
            answers = {"/usr/bin/systemctl": units,
                       "/usr/bin/gnome-extensions": "another-window-session-manager@gmail.com\n"}
            with patch.object(lifecycle, "_read_command", side_effect=lambda argv: answers[argv[0]]):
                self.assertEqual([
                    "one.timer also restores windows", "two.service also restores windows",
                    "awsm.desktop starts Another Window Session Manager",
                    "google-chrome.desktop lets Chrome restore its own windows",
                    "Another Window Session Manager also restores windows",
                    "tmux Continuum also restores terminals"], lifecycle.owner_conflicts())

    def test_login_waits_only_for_a_check_without_an_answer(self):
        config = Configuration({}, {}, {}, True, True)
        silent = StateError("/usr/bin/gnome-extensions does not answer")
        for replies, seconds, calls, message in (
                ([silent, silent, []], 20, 3, None), ([silent] * 9, 5, 5, "does not answer"), ([silent], 0, 1, "does not answer"),
                ([silent, ["one.timer also restores windows"]], 20, 2, "one.timer")):
            with self.subTest(message), patch.object(lifecycle, "owner_conflicts", side_effect=replies) as owner, \
                    patch.object(lifecycle, "time", Mock(monotonic=Mock(side_effect=range(100)), sleep=Mock())):
                if message:
                    with self.assertRaisesRegex(Critical, message):
                        lifecycle._require_owner(config, seconds)
                else:
                    lifecycle._require_owner(config, seconds)
                self.assertEqual(calls, owner.call_count)
