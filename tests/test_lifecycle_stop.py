"""Ending an app that keeps its window, and an app with its own way to stop."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from workspace_state import lifecycle_external as external, lifecycle_force as force
from workspace_state.lifecycle_store import Workspace
from workspace_state.steps import NotDone

APP = f"/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice/app-fixture-1.scope"


class EndAppTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / APP.lstrip("/")).mkdir(parents=True)
        self.enterContext(patch.object(force, "CGROUP_ROOT", self.root))
        self.group = self.enterContext(patch.object(force, "cgroup", return_value=APP))
        self.enterContext(patch.object(force, "TERM_SECONDS", .3))

    def start(self, script="exec sleep 30"):
        process = subprocess.Popen(["/bin/sh", "-c", script])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        with (self.root / APP.lstrip("/") / "cgroup.procs").open("a") as stream:
            stream.write(f"{process.pid}\n")
        return process

    def window(self, window_id, process):
        return {"id": window_id, "pid": process.pid}

    def test_the_whole_app_ends_when_all_its_windows_close(self):
        main, helper = self.start(), self.start()
        windows = [self.window(1, main), {"id": 9, "pid": 1}]
        self.assertTrue(force.end_app(windows[0], windows, {1}))
        self.assertEqual((-15, -15), (main.wait(2), helper.wait(2)))

    def test_an_app_that_ignores_the_request_is_killed(self):
        ready = self.root / "ready"
        main = self.start(f"trap '' TERM; touch {ready}; while :; do sleep .05; done")
        while not ready.exists():
            pass
        self.assertTrue(force.end_app(self.window(1, main), [self.window(1, main)], {1}))
        self.assertEqual(-9, main.wait(2))

    def test_an_app_with_a_window_that_stays_is_left_alone(self):
        main = self.start()
        self.assertFalse(force.end_app(self.window(1, main), [self.window(1, main), self.window(2, main)], {1}))
        self.assertIsNone(main.poll())

    def test_only_its_own_processes_end_when_it_shares_a_unit_with_another_app(self):
        main, other = self.start(), self.start()
        windows = [self.window(1, main), self.window(2, other)]
        self.assertTrue(force.end_app(windows[0], windows, {1}))
        self.assertEqual((-15, None), (main.wait(2), other.poll()))

    def test_the_desktop_terminals_and_foreign_processes_are_never_ended(self):
        main = self.start()
        with patch.object(force, "PROTECTED", frozenset({Path(f"/proc/{main.pid}/exe").resolve().name, "sleep", "sh", "dash"})):
            self.assertFalse(force.end_app(self.window(1, main), [self.window(1, main)], {1}))
        with patch.object(force.os, "getuid", return_value=os.getuid() + 1):
            self.assertFalse(force.end_app(self.window(1, main), [self.window(1, main)], {1}))
        self.group.return_value = "/system.slice/fixture.service"
        self.assertFalse(force.end_app(self.window(1, main), [self.window(1, main)], {1}))
        self.assertIsNone(main.poll())
        self.assertLessEqual({"kitty", "tmux", "gnome-shell", "agent-deck"}, force.PROTECTED)


class HelperTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.window = {"id": 22, "pid": os.getpid(), "app_id": "Fixture.Viewer", "wm_class": ""}

    def workspace(self, script):
        path = self.root / "stop"
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return Workspace("lab", "Lab", external_app_ids=("fixture.viewer",),
                         external_stop_argv=(("fixture.viewer", (str(path),)),))

    def stop(self, script):
        external.stop(self.workspace(script), self.window, "epoch", "Viewer")

    def test_the_helper_is_found_by_the_app_of_the_window(self):
        workspace = self.workspace("true")
        self.assertEqual("fixture.viewer", external.helper(workspace, self.window)[0])
        self.assertIsNone(external.helper(workspace, {"app_id": "other", "wm_class": None}))
        self.assertIsNone(external.helper(Workspace("main", "Main"), self.window))

    def test_the_helper_learns_which_window_it_stops(self):
        output = self.root / "environment"
        self.stop(f"env > {output}; echo '{json.dumps({'outcome': 'stopped'})}'")
        environment = dict(line.split("=", 1) for line in output.read_text().splitlines() if "=" in line)
        self.assertEqual(("22", str(os.getpid()), "epoch", "fixture.viewer", "lab", "Lab"), tuple(
            environment[f"WSCTL_EXTERNAL_{key}"] for key in (
                "WINDOW_ID", "WINDOW_PID", "EPOCH", "APP_ID", "WORKSPACE_ID", "WORKSPACE_NAME")))

    def test_a_refusal_or_a_failure_is_one_sentence(self):
        blocked = json.dumps({"outcome": "blocked", "reason": "busy"})
        for script, sentence in ((f"echo '{blocked}'; exit 1", "Viewer is still in use and stays open"),
                                 (f"echo '{json.dumps({'outcome': 'blocked'})}'", "Viewer refused to stop and stays open"),
                                 ("exit 3", "Viewer could not be stopped")):
            with self.subTest(script), self.assertRaisesRegex(NotDone, sentence):
                self.stop(script)
        with patch.object(external, "HELPER_SECONDS", .05), self.assertRaisesRegex(NotDone, "did not stop in time"):
            self.stop("sleep 5")

    def test_an_app_that_has_just_ended_needs_no_helper(self):
        with patch.object(external.graphical_stop, "process", return_value=None), \
                patch.object(external.subprocess, "Popen") as start:
            self.stop("true")
        start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
