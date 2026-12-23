from argparse import Namespace
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from workspace_state import lifecycle
from workspace_state.lifecycle_store import Configuration, StateError, Workspace


class ActivityOwnerTests(TestCase):
    def test_only_running_managed_mode_allows_compact_layout(self):
        with TemporaryDirectory() as directory, patch.dict(
            "os.environ", {"XDG_CONFIG_HOME": directory, "XDG_DATA_HOME": directory}
        ), patch.object(lifecycle.subprocess, "run", return_value=Mock(returncode=1)):
            for reply, allowed in (
                ('(\'{"version":1,"managed_mode":true}\',)', True),
                ('(\'{"version":1,"managed_mode":false}\',)', False),
                ('(\'{"version":2,"managed_mode":true}\',)', False),
                ('(\'{"version":true,"managed_mode":true}\',)', False),
                ('(\'{"version":1,"managed_mode":"true"}\',)', False),
                ('invalid reply', False),
                (None, False),
            ):
                with self.subTest(reply=reply):
                    def read(argv):
                        if argv[0].endswith("systemctl"):
                            return "LoadState=loaded\nActiveState=inactive\nUnitFileState=linked\nJob=\n"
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

    def test_login_waits_for_native_desktop_before_checking_owner(self):
        config = Configuration({"main": Workspace("main", "Main")}, {}, {}, True, True)
        calls = []

        def deny(_config):
            calls.append("owner")
            raise StateError("owner unresolved")

        with patch.object(lifecycle.state_store, "load_config", return_value=config), \
                patch.object(lifecycle, "Store"), \
                patch("workspace_state.cli._wait_for_shell", side_effect=lambda *args: calls.append("ready")), \
                patch.object(lifecycle, "_require_owner", side_effect=deny):
            with self.assertRaisesRegex(StateError, "owner unresolved"):
                lifecycle.cmd_lifecycle(Namespace(lifecycle_command="login"))
        self.assertEqual(calls, ["ready", "owner"])

    def test_login_waits_only_for_an_unanswered_owner_probe(self):
        config = Configuration({"main": Workspace("main", "Main")}, {}, {}, True, True)
        unanswered = StateError("restoration ownership is not exclusive: "
                                "restoration owner could not be checked: /usr/bin/gnome-extensions")
        for replies, expected in (([unanswered, unanswered, StateError("owner unresolved")], 3),
                                  ([unanswered] * 100, lifecycle.OWNER_PROBE_SECONDS)):
            with self.subTest(expected=expected):
                owner, clock = Mock(side_effect=replies), iter(range(100))  # One second per probe.
                with patch.object(lifecycle.state_store, "load_config", return_value=config), \
                        patch.object(lifecycle, "Store"), patch("workspace_state.cli._wait_for_shell"), \
                        patch.object(lifecycle, "_require_owner", owner), \
                        patch.object(lifecycle, "time", Mock(monotonic=lambda: next(clock), sleep=Mock())):
                    with self.assertRaises(StateError):
                        lifecycle.cmd_lifecycle(Namespace(lifecycle_command="login"))
                self.assertEqual(owner.call_count, expected)
