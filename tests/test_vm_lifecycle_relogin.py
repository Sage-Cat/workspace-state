"""Exercise relogin safety gates and exact completion evidence without a VM."""

import copy
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent / "integration"))
import run_vm_lifecycle_relogin as runner


MANIFEST = {
    "version": 1,
    "direct_workspace": "project",
    "workspaces": {
        "main": {"name": "Main", "window_kinds": {"chrome": 1}, "desktop_apps": {},
                 "sessions": 0, "runtime_ids": []},
        "project": {"name": "Project", "window_kinds": {"vscode": 1}, "desktop_apps": {},
                    "sessions": 0, "runtime_ids": []},
    },
    "profiles": {"work": {"main": "active", "project": "active"}},
}
RELEASE = "r-" + "1" * 24


def receipt(restart=False):
    events = [
        {"event": "preflight", "profile": "work", "states": MANIFEST["profiles"]["work"], "live": 2, "saved": 2},
        {"event": "logout-request", "profile": "work"},
        {"event": "logout-complete"},
        {"event": "login-active", "autologin_restart": restart},
        {"event": "complete", "profile": "work", "release": RELEASE, "relogin_cases": 1, "saved": 2, "live": 2,
         "same_boot": True, "new_session": True, "new_shell_epoch": True, "new_restore_invocation": True,
         "checkpoint_timer_active": True, "autologin_restart": restart},
    ]
    if restart:
        events.insert(3, {"event": "autologin-restart"})
    return events


class ReloginEvidenceTests(unittest.TestCase):
    def args(self, restart=False):
        return SimpleNamespace(expected_release=RELEASE, initial_profile="work", autologin=restart)

    def test_exact_event_sequence_confirms_new_login(self):
        self.assertEqual(runner.verify_events(receipt(), self.args(), MANIFEST)["relogin_cases"], 1)
        self.assertTrue(runner.verify_events(receipt(True), self.args(True), MANIFEST)["autologin_restart"])

    def test_rejects_wrong_release_unverified_state_or_another_boot(self):
        for field, value in (("release", "r-" + "2" * 24), ("saved", 1), ("live", 1),
                             ("same_boot", False), ("new_session", False), ("new_shell_epoch", False),
                             ("new_restore_invocation", False), ("checkpoint_timer_active", False),
                             ("profile", "other"), ("relogin_cases", 0)):
            with self.subTest(field=field):
                events = copy.deepcopy(receipt())
                events[-1][field] = value
                with self.assertRaises(ValueError):
                    runner.verify_events(events, self.args(), MANIFEST)

    def test_rejects_unpermitted_gdm_restart_and_missing_logout(self):
        with self.assertRaises(ValueError):
            runner.verify_events(receipt(True), self.args(False), MANIFEST)
        events = receipt()
        del events[2]
        with self.assertRaises(ValueError):
            runner.verify_events(events, self.args(), MANIFEST)


class ReloginGuardTests(unittest.TestCase):
    def setUp(self):
        self.witness = {"__name__": "test_witness"}
        exec(compile(runner.source_text(), "relogin-witness", "exec"), self.witness)

    def test_persisted_monitor_layout_must_match_live_fixture_before_logout(self):
        expected = [
            {"connector": "Virtual-1", "x": 0, "y": 0, "width": 1920, "height": 1080,
             "scale": 1, "primary": True},
            {"connector": "Virtual-2", "x": 1920, "y": 0, "width": 1280, "height": 800,
             "scale": 2, "primary": False},
        ]
        first = """<logicalmonitor><x>0</x><y>0</y><scale>1</scale><primary>yes</primary>
          <monitor><monitorspec><connector>Virtual-1</connector></monitorspec>
          <mode><width>1920</width><height>1080</height></mode></monitor></logicalmonitor>"""
        second = """<logicalmonitor><x>1920</x><y>0</y><scale>2</scale>
          <monitor><monitorspec><connector>Virtual-2</connector></monitorspec>
          <mode><width>2560</width><height>1600</height></mode></monitor></logicalmonitor>"""

        def configuration(rows):
            return '<configuration><layoutmode>logical</layoutmode>' + rows + '</configuration>'

        valid = configuration(first + second)
        stale = valid.replace('<width>2560</width>', '<width>1920</width>')
        verify = self.witness["verify_persisted_monitors"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "monitors.xml"
            verify(path, None)  # An older manifest without topology still works.
            with self.assertRaisesRegex(self.witness["MatrixFailure"], "missing, unreadable or malformed"):
                verify(path, expected)

            def write(configurations):
                path.write_text('<monitors version="2">' + configurations + '</monitors>')

            write(valid)
            verify(path, expected)
            write(stale + valid)  # GNOME retains other valid configurations.
            verify(path, expected)
            for wrong in (stale, valid + valid, valid.replace('<x>1920</x>', '<x>1919</x>'),
                          valid.replace('<scale>2</scale>', '<scale>1</scale>'),
                          valid.replace('<primary>yes</primary>', ''), valid.replace('Virtual-2', 'Virtual-3'),
                          valid.replace('<height>1600</height>', '<height>1599</height>')):
                with self.subTest(wrong=wrong):
                    write(wrong)
                    with self.assertRaisesRegex(self.witness["MatrixFailure"], "matching persisted logical monitor layout"):
                        verify(path, expected)
            write(valid.replace('<scale>2</scale>', '<scale>invalid</scale>'))
            with self.assertRaisesRegex(self.witness["MatrixFailure"], "invalid monitor geometry or scale"):
                verify(path, expected)
            path.write_text("<monitors>")
            with self.assertRaisesRegex(self.witness["MatrixFailure"], "missing, unreadable or malformed"):
                verify(path, expected)

    def login(self, identifier, name="tester", seat="seat0", state="active", session_type="wayland",
              service="gdm-autologin", role="user"):
        return {"id": identifier, "Name": name, "Seat": seat, "Active": "yes", "Remote": "no",
                "Type": session_type, "Class": role, "State": state, "Service": service}

    def wait(self, sessions, *, autologin=True, timeout=45):
        elapsed = 0

        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds

        old = self.login("old")
        args = SimpleNamespace(expect_user="tester", expected_release=RELEASE, autologin=autologin)
        operation = Mock()
        replacements = {"sessions": sessions, "time": SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep),
                        "guest_guard": Mock(return_value=RELEASE), "command_ok": operation, "event": Mock()}
        with patch.dict(self.witness, replacements):
            try:
                actual = self.witness["wait_login"](args, old, timeout)
                return actual, operation
            except self.witness["MatrixFailure"] as exc:
                return exc, operation

    def test_never_restart_gdm_while_old_session_or_another_user_exists(self):
        for rows in ([self.login("old")], [self.login("wrong", name="other")]):
            with self.subTest(rows=rows):
                outcome, operation = self.wait(Mock(return_value=rows))
                self.assertIsInstance(outcome, self.witness["MatrixFailure"])
                operation.assert_not_called()

    def test_normal_new_session_does_not_restart_gdm(self):
        new = self.login("new")
        outcome, operation = self.wait(Mock(return_value=[new]))
        self.assertEqual(outcome, (new, False))
        operation.assert_not_called()

    def test_restart_requires_explicit_permission_and_empty_user_seat(self):
        greeter = self.login("greeter", name="gdm", role="greeter")
        outcome, operation = self.wait(Mock(return_value=[greeter]), autologin=False)
        self.assertIsInstance(outcome, self.witness["MatrixFailure"])
        operation.assert_not_called()

        new = self.login("new")
        # Hold a real greeter until the 15-second autologin grace expires,
        # followed by the final seat check and the subsequent new login.
        outcome, operation = self.wait(Mock(side_effect=[[greeter]] * 32 + [[new]]))
        self.assertEqual(outcome, (new, True))
        operation.assert_called_once_with(["sudo", "-n", "systemctl", "restart", "gdm3"], 45,
                                          "could not restart disposable guest GDM")


if __name__ == "__main__":
    unittest.main()
