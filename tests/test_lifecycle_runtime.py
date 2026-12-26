from __future__ import annotations

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from workspace_state import lifecycle_runtime as runtime, util
from workspace_state.lifecycle_store import Application, Workspace
from workspace_state.steps import NotDone
from workspace_state.util import CommandError

USER = f"/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service"


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Workspace("writing", "Writing", background_io_weight=30)
        self.app = Application("worker", "writing", ("/usr/bin/sleep", "10"), True)
        self.answers = []
        self.commands = []
        self.enterContext(patch.object(runtime, "run", side_effect=self.run_command))

    def run_command(self, command, **_):
        self.commands.append(list(command))
        answer = self.answers.pop(0) if self.answers else ""
        if isinstance(answer, Exception):
            raise answer
        return answer

    def test_states_of_the_configured_services(self):
        other = Application("other", "writing", ("/usr/bin/true",))
        self.assertEqual({}, runtime.states(self.workspace, []))
        self.assertEqual([], self.commands)
        self.answers = ["active\n\ninactive\n", CommandError("no manager")]
        self.assertEqual({"worker": "running", "other": "stopped"}, runtime.states(self.workspace, [self.app, other]))
        self.assertEqual({"worker": "unknown"}, runtime.states(self.workspace, [self.app]))

    def test_a_service_starts_once_in_the_slice_of_its_workspace(self):
        self.answers = ["inactive\n"]
        runtime.start(self.workspace, self.app)
        command = self.commands[1]
        self.assertIn(f"--slice={runtime.slice_name(self.workspace)}", command)
        self.assertEqual(["--", "/usr/bin/sleep", "10"], command[-3:])
        self.commands.clear()
        self.answers = ["active\n"]
        runtime.start(self.workspace, self.app)
        self.assertEqual(1, len(self.commands))
        self.answers = ["inactive\n", CommandError("refused")]
        with self.assertRaisesRegex(NotDone, "worker did not start"):
            runtime.start(self.workspace, self.app)

    def test_all_services_stop_with_their_slice(self):
        runtime.stop_all(self.workspace)
        self.assertEqual([[runtime.SYSTEMCTL, "--user", "stop", runtime.slice_name(self.workspace)]], self.commands)

    def test_only_a_desktop_app_has_a_unit_to_weigh(self):
        for group, unit in ((f"{USER}/app.slice/app-gnome-fixture-1.scope", "app-gnome-fixture-1.scope"),
                            (f"{USER}/app.slice/app-chrome.slice/app-chrome-2.scope/tab", "app-chrome-2.scope"),
                            (f"{USER}/session.slice/org.gnome.Shell@wayland.service", None),
                            ("/user.slice/user-1.slice/session-2.scope", None), ("/system.slice/x.service", None),
                            (None, None)):
            with self.subTest(group):
                self.assertEqual(unit, runtime.app_unit(group))

    def test_an_app_gets_the_highest_weight_of_its_windows_and_only_a_change_is_sent(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        groups = {10: f"{USER}/app.slice/one.scope", 11: f"{USER}/app.slice/one.scope/child",
                  12: f"{USER}/app.slice/two.scope", 13: f"{USER}/session.slice/shell.service", 14: None}
        for name, current in (("app.slice/one.scope", 20), ("app.slice/two.scope", 20),
                              (runtime.slice_name(self.workspace), 100)):
            path = root / USER.lstrip("/") / name
            path.mkdir(parents=True)
            (path / "cpu.weight").write_text(f"{current}\n")
            (path / "io.weight").write_text("default 100\n")
        with patch.object(runtime, "CGROUP_ROOT", root), patch.object(runtime, "cgroup", side_effect=groups.get):
            runtime.set_weights([(10, 20), (11, 100), (12, 20), (13, 20), (14, 20)], [(self.workspace, "background")])
        self.assertEqual([["one.scope", "CPUWeight=100"],
                          [runtime.slice_name(self.workspace), "CPUWeight=20", "IOWeight=30"]],
                         [command[4:] for command in self.commands])

    def test_a_graphical_app_starts_with_the_weight_of_the_step(self):
        result = type("Result", (), {"returncode": 0})
        with patch.object(util.subprocess, "run", return_value=result) as start:
            util.launch_graphical_service(["/usr/bin/true"], "fixture")
            self.assertNotIn("CPUWeight", " ".join(start.call_args.args[0]))
            token = util.LAUNCH_CPU_WEIGHT.set(20)
            self.addCleanup(util.LAUNCH_CPU_WEIGHT.reset, token)
            util.launch_graphical_service(["/usr/bin/true"], "fixture")
            self.assertIn("--property=CPUWeight=20", start.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
